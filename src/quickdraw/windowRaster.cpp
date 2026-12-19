#include <base/common.h>
#include <quickdraw/windowRaster.h>
#include <quickdraw/cquick.h>
#include <quickdraw/rgbutil.h>
#include <wind/wind.h>
#include <wind/windFrontend.h>
#include <vdriver/vdriver.h>

#include <algorithm>
#include <array>
#include <cstring>
#include <map>
#include <memory>
#include <ranges>

namespace Executor
{
namespace
{

struct DisposePixels
{
    void operator()(char* pixels) const
    {
        const auto error = LM(MemErr).get();
        DisposePtr(pixels);
        LM(MemErr) = error;
    }
};

struct Raster
{
    std::unique_ptr<char, DisposePixels> data;
    WindowRect bounds = {};     // Relative to the window's content origin.
    int stride = 0;
    int depth = 0;
    std::array<RGBColor, 256> colours{};
    std::optional<WindowRect> dirty;
};

std::map<WindowPtr, Raster> rasters;
bool enabled = false;
WindowPtr managerWindow = nullptr;

bool valid(WindowRect r)
{
    return r.left < r.right && r.top < r.bottom;
}

WindowRect intersect(WindowRect a, WindowRect b)
{
    return {std::max(a.top, b.top), std::max(a.left, b.left),
            std::min(a.bottom, b.bottom), std::min(a.right, b.right)};
}

WindowRect offset(WindowRect r, int h, int v)
{
    return {r.top + v, r.left + h, r.bottom + v, r.right + h};
}

WindowRect rectOf(const Rect& r)
{
    return {r.top, r.left, r.bottom, r.right};
}

WindowRect screenBounds(WindowPtr w, const Raster& raster)
{
    return offset(raster.bounds, PORT_RECT(w).left - PORT_BOUNDS(w).left,
                  PORT_RECT(w).top - PORT_BOUNDS(w).top);
}

const rgb_spec_t& directFormat(int depth)
{
    return depth == 16 ? mac_16bpp_rgb_spec : mac_32bpp_rgb_spec;
}

struct PixelRows
{
    uint8_t* data;
    WindowRect bounds;
    int stride;
    int depth;

    uint8_t* row(int y) const { return data + size_t(y - bounds.top) * stride; }
    int bit(int x) const { return (x - bounds.left) * depth; }
};

PixelRows rowsOf(const Raster& raster)
{
    return {reinterpret_cast<uint8_t*>(raster.data.get()), raster.bounds, raster.stride, raster.depth};
}

uint32_t readPixel(PixelRows rows, int x, int y)
{
    const auto* row = rows.row(y);
    const int bit = rows.bit(x);
    if(rows.depth <= 8)
        return (row[bit / 8] >> (8 - rows.depth - bit % 8)) & ((1u << rows.depth) - 1);
    if(rows.depth == 16)
    {
        uint16_t pixel;
        std::memcpy(&pixel, row + bit / 8, sizeof(pixel));
        return pixel;
    }
    uint32_t pixel;
    std::memcpy(&pixel, row + bit / 8, sizeof(pixel));
    return pixel;
}

void writePixel(PixelRows rows, int x, int y, uint32_t pixel)
{
    auto* row = rows.row(y);
    const int bit = rows.bit(x);
    if(rows.depth <= 8)
    {
        const int shift = 8 - rows.depth - bit % 8;
        const auto mask = ((1u << rows.depth) - 1) << shift;
        row[bit / 8] = (row[bit / 8] & ~mask) | ((pixel << shift) & mask);
    }
    else if(rows.depth == 16)
    {
        const auto word = uint16_t(pixel);
        std::memcpy(row + bit / 8, &word, sizeof(word));
    }
    else
        std::memcpy(row + bit / 8, &pixel, sizeof(pixel));
}

RGBColor decode(const Raster& raster, int x, int y)
{
    const auto pixel = readPixel(rowsOf(raster), x, y);
    if(raster.depth <= 8)
        return raster.colours[pixel];
    const auto& format = directFormat(raster.depth);
    RGBColor colour;
    format.pixel_to_rgbcolor(&format, pixel, &colour);
    return colour;
}

uint32_t encode(const Raster& raster, RGBColor colour)
{
    if(raster.depth <= 8)
        return ROMlib_search_proc(&colour);
    const auto& format = directFormat(raster.depth);
    return format.rgbcolor_to_pixel(&format, &colour, true);
}

void updateColours(Raster& raster)
{
    if(raster.depth <= 8)
    {
        const CTabHandle table = PIXMAP_TABLE(GD_PMAP(LM(MainDevice)));
        const int n = std::min<int>(CTAB_SIZE(table) + 1, 1 << raster.depth);
        const ColorSpec* entries = CTAB_TABLE(table);
        for(int i = 0; i < n; ++i)
            raster.colours[i] = entries[i].rgb;
    }
}

auto rasterForPixels(const PixMap& map)
{
    return std::ranges::find_if(rasters, [&](const auto& entry) {
        return entry.second.data && map.baseAddr == entry.second.data.get();
    });
}

bool matchesPort(GrafPtr port, const BitMap* original, const PixMap* logical = nullptr)
{
    if(!port)
        return false;
    if(original == PORT_BITS_FOR_COPY(port))
        return true;
    if(!CGrafPort_p(port))
        return false;
    const auto* pixmap = (*CPORT_PIXMAP(port)).get();
    return pixmap && (logical == pixmap || original == reinterpret_cast<const BitMap*>(pixmap));
}

void markDirty(Raster& raster, WindowRect rect)
{
    if(raster.dirty)
    {
        const auto old = *raster.dirty;
        rect = {std::min(old.top, rect.top), std::min(old.left, rect.left),
                std::max(old.bottom, rect.bottom), std::max(old.right, rect.right)};
    }
    raster.dirty = rect;
}

// Each scanline partitions the guest screen by the frontmost Macintosh
// surface. GEM stacking and occlusion never enter this map.
enum class ScreenLayer { desktop, frame, content, overlay };

struct ScreenSpan
{
    int left, right;
    ScreenLayer layer;
    WindowPtr window = nullptr;
};

struct LegacyScreen
{
    PixelRows pixels{};
    std::vector<uint8_t> shadow;
    std::vector<uint8_t> desktop;
    std::vector<std::vector<ScreenSpan>> spans;

    PixelRows shadowRows() { return {shadow.data(), pixels.bounds, pixels.stride, pixels.depth}; }
    PixelRows desktopRows() { return {desktop.data(), pixels.bounds, pixels.stride, pixels.depth}; }
};

LegacyScreen legacyScreen;

void copySpan(PixelRows dst, int x, int y, PixelRows src, int srcX, int srcY, int count)
{
    // Both sides use the same guest pixel format, including palette indices.
    while(count && (dst.bit(x) % 8 || src.bit(srcX) % 8))
    {
        writePixel(dst, x++, y, readPixel(src, srcX++, srcY));
        --count;
    }
    const int bytes = count * dst.depth / 8;
    if(bytes)
        std::memcpy(dst.row(y) + dst.bit(x) / 8, src.row(srcY) + src.bit(srcX) / 8, bytes);
    const int copied = bytes * 8 / dst.depth;
    for(int i = copied; i < count; ++i)
        writePixel(dst, x + i, y, readPixel(src, srcX + i, srcY));
}

void overlayRegion(const WindowRegion& region, ScreenLayer layer, WindowPtr window)
{
    std::vector<ScreenSpan> updated;
    for(const auto rect : region)
    {
        const auto clip = intersect(rect, legacyScreen.pixels.bounds);
        if(!valid(clip))
            continue;
        const ScreenSpan cover{clip.left, clip.right, layer, window};
        for(int y = clip.top; y < clip.bottom; ++y)
        {
            auto& row = legacyScreen.spans[y];
            updated.clear();
            for(const auto span : row)
            {
                if(span.right <= clip.left || span.left >= clip.right)
                    updated.push_back(span);
                else
                {
                    if(span.left < clip.left)
                        updated.push_back({span.left, clip.left, span.layer, span.window});
                    if(span.left <= clip.left)
                        updated.push_back(cover);
                    if(span.right > clip.right)
                        updated.push_back({clip.right, span.right, span.layer, span.window});
                }
            }
            row.swap(updated);
        }
    }
}

bool sameScreenLayout(const WindowSurface& a, const WindowSurface& b)
{
    return a.id == b.id && a.role == b.role && a.visible == b.visible
        && (!a.visible || (a.contentBounds == b.contentBounds && a.structure == b.structure
                           && a.content == b.content));
}

bool sameScreenBytes(const uint8_t* a, const uint8_t* b, size_t count)
{
#if PARAMAC_PTOS && defined(__m68k__)
    // ptLibc's byte-by-byte memcmp is expensive on a whole screen. Use
    // fixed-size copies so the compiler can compare native words directly.
    while(count >= sizeof(uint32_t))
    {
        uint32_t first, second;
        std::memcpy(&first, a, sizeof(first));
        std::memcpy(&second, b, sizeof(second));
        if(first != second)
            return false;
        a += sizeof(first);
        b += sizeof(second);
        count -= sizeof(first);
    }
#endif
    return std::memcmp(a, b, count) == 0;
}

void projectScreenRect(WindowRect rect, WindowPtr only = nullptr)
{
    const auto screen = legacyScreen.pixels;
    const auto shadow = legacyScreen.shadowRows();
    const auto desktop = legacyScreen.desktopRows();
    rect = intersect(rect, screen.bounds);
    for(int y = rect.top; y < rect.bottom; ++y)
        for(const auto span : legacyScreen.spans[y])
        {
            const int left = std::max(span.left, rect.left);
            const int right = std::min(span.right, rect.right);
            if(left >= right)
                continue;
            if(span.layer == ScreenLayer::overlay || (only && span.window != only))
                continue;
            auto source = desktop;
            const auto it = rasters.find(span.window);
            if(it != rasters.end() && it->second.data && it->second.depth == screen.depth)
            {
                const auto& raster = it->second;
                const auto bounds = screenBounds(span.window, raster);
                if(y >= bounds.top && y < bounds.bottom && left >= bounds.left && right <= bounds.right)
                {
                    source = rowsOf(raster);
                    source.bounds = bounds;
                }
            }
            copySpan(screen, left, y, source, left, y, right - left);
            copySpan(shadow, left, y, screen, left, y, right - left);
        }
}

bool importScreenRect(WindowRect rect)
{
    const auto screen = legacyScreen.pixels;
    if(!screen.data || !windowFrontendCanReadScreen() || screen.data != vdriver->framebuffer())
        return false;
    const auto shadow = legacyScreen.shadowRows();
    const auto desktop = legacyScreen.desktopRows();
    rect = intersect(rect, screen.bounds);
    if(!valid(rect))
        return false;
    if(rect == screen.bounds
       && sameScreenBytes(screen.data, shadow.data, legacyScreen.shadow.size()))
        return false;

    bool damaged = false;
    for(int y = rect.top; y < rect.bottom; ++y)
    {
        const int first = screen.bit(rect.left) / 8;
        const int last = (screen.bit(rect.right) + 7) / 8;
        if(sameScreenBytes(screen.row(y) + first, shadow.row(y) + first, last - first))
            continue;
        for(const auto span : legacyScreen.spans[y])
        {
            const int left = std::max(span.left, rect.left);
            const int right = std::min(span.right, rect.right);
            if(left >= right)
                continue;
            if(span.layer == ScreenLayer::desktop)
                copySpan(desktop, left, y, screen, left, y, right - left);
            if(span.layer == ScreenLayer::frame)
                copySpan(screen, left, y, shadow, left, y, right - left);
            if(span.layer == ScreenLayer::content)
            {
                const auto it = rasters.find(span.window);
                if(it != rasters.end() && it->second.data && it->second.depth == screen.depth)
                {
                    auto& raster = it->second;
                    const auto bounds = screenBounds(span.window, raster);
                    const auto clip = intersect(bounds, {y, left, y + 1, right});
                    auto dst = rowsOf(raster);
                    dst.bounds = bounds;
                    int firstChanged = clip.right;
                    int lastChanged = clip.left;
                    if(valid(clip))
                        for(int x = clip.left; x < clip.right; ++x)
                        {
                            const auto pixel = readPixel(screen, x, y);
                            if(pixel != readPixel(shadow, x, y))
                            {
                                writePixel(dst, x, y, pixel);
                                firstChanged = std::min(firstChanged, x);
                                lastChanged = x + 1;
                            }
                        }
                    if(firstChanged < lastChanged)
                    {
                        markDirty(raster, offset({y, firstChanged, y + 1, lastChanged},
                                                 raster.bounds.left - bounds.left,
                                                 raster.bounds.top - bounds.top));
                        damaged = true;
                    }
                }
            }
            copySpan(shadow, left, y, screen, left, y, right - left);
        }
        // Padding is outside the visible pixel coordinates.
        if(rect.right == screen.bounds.right)
        {
            const int bits = screen.bit(rect.right);
            const int end = (bits + 7) / 8;
            if(bits % 8)
            {
                const auto padding = uint8_t(0xff >> (bits % 8));
                shadow.row(y)[end - 1] = (shadow.row(y)[end - 1] & ~padding)
                    | (screen.row(y)[end - 1] & padding);
            }
            std::memcpy(shadow.row(y) + end, screen.row(y) + end, screen.stride - end);
        }
    }
    return damaged;
}

}

void enableWindowRasters(bool on)
{
    enabled = on;
    if(!on)
        resetWindowRasters();
}

bool windowRastersEnabled()
{
    return enabled;
}

bool importLegacyScreen()
{
    return importScreenRect(legacyScreen.pixels.bounds);
}

void importLegacyScreenCopy(const PixMap& pixmap, const Rect& rect)
{
    if(enabled && active_screen_addr_p(&pixmap))
        importScreenRect(offset(rectOf(rect), -pixmap.bounds.left, -pixmap.bounds.top));
}

void projectLegacyScreen(const WindowFrame& frame, const WindowFrame* previous)
{
    if(!enabled || !LM(MainDevice))
        return;
    const auto* map = (*GD_PMAP(LM(MainDevice))).get();
    PixelRows screen{reinterpret_cast<uint8_t*>(map->baseAddr.get()), rectOf(map->bounds),
                     PIXMAP_ROWBYTES(GD_PMAP(LM(MainDevice))), map->pixelSize};
    if(!screen.data || !valid(screen.bounds))
        return;
    const auto old = legacyScreen.pixels;
    const bool newMode = screen.data != old.data || screen.bounds != old.bounds
        || screen.stride != old.stride || screen.depth != old.depth;
    if(newMode)
    {
        const auto size = size_t(screen.stride) * (screen.bounds.bottom - screen.bounds.top);
        legacyScreen.pixels = screen;
        legacyScreen.shadow.assign(screen.data, screen.data + size);
        legacyScreen.desktop = legacyScreen.shadow;
    }

    const auto layers = std::views::filter([](const WindowSurface& surface) {
        return surface.visible && surface.role != WindowRole::dragOutline;
    });
    if(newMode || !previous
       || !std::ranges::equal(frame.surfaces | layers, previous->surfaces | layers, sameScreenLayout))
    {
        // The main device begins at (0,0). Rebuild coverage on geometry or
        // stacking changes. Ordinary drawing only projects the damage below.
        legacyScreen.spans.assign(screen.bounds.bottom, {{screen.bounds.left, screen.bounds.right,
                                                         ScreenLayer::desktop}});
        for(const auto& surface : frame.surfaces | layers | std::views::reverse)
        {
            if(surface.role == WindowRole::menu || surface.role == WindowRole::menuBar)
                overlayRegion(surface.structure, ScreenLayer::overlay, nullptr);
            else
            {
                const auto window = windowForFrontendId(surface.id);
                overlayRegion(surface.structure, ScreenLayer::frame, window);
                overlayRegion(surface.content, ScreenLayer::content, window);
            }
        }
        projectScreenRect(screen.bounds);
        return;
    }
    for(const auto& damage : frame.damage)
        if(const auto window = windowForFrontendId(damage.id))
            for(auto rect : damage.region)
                projectScreenRect(rect, window);
}

void prepareWindowRaster(const PixMap& pixmap, const Rect& rect)
{
    if(!enabled || !windowFrontendCanReadScreen())
        return;
    const auto it = rasterForPixels(pixmap);
    if(it == rasters.end())
        return;
    const auto bounds = screenBounds(it->first, it->second);
    const auto global = offset(rectOf(rect), bounds.left - pixmap.bounds.left, bounds.top - pixmap.bounds.top);
    importScreenRect(intersect(global, bounds));
}

void resetWindowRasters()
{
    legacyScreen = {};
    rasters.clear();
}

void closeWindowRaster(WindowPtr window)
{
    rasters.erase(window);
}

bool hasWindowRaster(WindowPtr window)
{
    const auto it = rasters.find(window);
    return it != rasters.end() && bool(it->second.data);
}

void updateWindowRaster(WindowPtr window)
{
    if(!enabled || !window || !WINDOW_STRUCT_REGION(window))
        return;
    const auto bounds = offset(rectOf((*WINDOW_STRUCT_REGION(window))->rgnBBox),
                               PORT_BOUNDS(window).left - PORT_RECT(window).left,
                               PORT_BOUNDS(window).top - PORT_RECT(window).top);
    if(!valid(bounds))
        return;
    auto& old = rasters[window];
    const int depth = PIXMAP_PIXEL_SIZE(GD_PMAP(LM(MainDevice)));
    if(old.data && old.bounds == bounds && old.depth == depth)
        return;

    Raster next;
    next.depth = depth;
    next.bounds = bounds;
    next.stride = ((int64_t(bounds.right - bounds.left) * depth + 31) / 32) * 4;
    const auto bytes = int64_t(next.stride) * (bounds.bottom - bounds.top) + 4;
    if(next.stride >= 0x4000 || bytes > INT32_MAX - 64)
        return;
    {
        const auto error = LM(MemErr).get();
        TheZoneGuard zone(LM(ApplZone));
        next.data.reset(NewPtrClear(Size(bytes)));
        LM(MemErr) = error;
    }
    if(!next.data)
        return;

    TheGDeviceGuard device(LM(MainDevice));
    if(depth <= 8)
    {
        const auto gd = LM(MainDevice).get();
        const auto ctab = PIXMAP_TABLE(GD_PMAP(gd));
        if(CTAB_SEED(ctab) != ITAB_SEED(GD_ITABLE(gd)))
            MakeITable(ctab, GD_ITABLE(gd), GD_RES_PREF(gd));
    }
    updateColours(next);
    const RGBColor background = validate_colors_for_window(window)[wContentColor];
    const auto fill = encode(next, background);
    const auto overlap = old.data ? intersect(bounds, old.bounds) : WindowRect{};
    for(int y = bounds.top; y < bounds.bottom; ++y)
        for(int x = bounds.left; x < bounds.right; ++x)
        {
            uint32_t pixel = fill;
            if(x >= overlap.left && x < overlap.right && y >= overlap.top && y < overlap.bottom)
                pixel = old.depth == depth ? readPixel(rowsOf(old), x, y) : encode(next, decode(old, x, y));
            writePixel(rowsOf(next), x, y, pixel);
        }
    next.dirty = bounds;
    old = std::move(next);
}

void refreshWindowRasters()
{
    if(!enabled)
        return;
    for(auto& [window, raster] : rasters)
    {
        updateWindowRaster(window);
        if(raster.data)
        {
            if(raster.depth == PIXMAP_PIXEL_SIZE(GD_PMAP(LM(MainDevice))))
                updateColours(raster);
            raster.dirty = raster.bounds;
        }
    }
    flushWindowFrontend();
}

WindowRasterScope::WindowRasterScope(WindowPtr window) : previous_(managerWindow)
{
    if(enabled)
        managerWindow = window;
}

WindowRasterScope::~WindowRasterScope()
{
    managerWindow = previous_;
}

PixMap* redirectWindowPixmap(PixMap* logical, const BitMap* original, PixMap& local)
{
    if(!enabled || rasters.empty() || !active_screen_addr_p(logical))
        return logical;
    auto it = rasters.end();
    const auto port = qdGlobals().thePort.get();
    if(!original || matchesPort(port, original, logical))
        it = rasters.find((port == wmgr_port || port == LM(WMgrPort)) ? managerWindow : port);
    if(it == rasters.end() && original)
        it = std::ranges::find_if(rasters, [&](const auto& entry) {
            return matchesPort(entry.first, original, logical);
        });
    if(it == rasters.end() || !it->second.data)
        return logical;

    const auto& [window, raster] = *it;
    const auto bounds = offset(screenBounds(window, raster), logical->bounds.left, logical->bounds.top);
    local = *logical;
    local.baseAddr = raster.data.get();
    local.rowBytes = raster.stride | PIXMAP_DEFAULT_ROW_BYTES;
    local.pmTable = PIXMAP_TABLE(GD_PMAP(LM(MainDevice)));
    local.bounds = Rect{int16_t(bounds.top), int16_t(bounds.left),
                        int16_t(bounds.bottom), int16_t(bounds.right)};
    pixmap_set_pixel_fields(&local, raster.depth);
    return &local;
}

WindowPtr windowRasterPortForBitmap(const BitMap* bitmap)
{
    if(!enabled)
        return nullptr;
    const auto it = std::ranges::find_if(rasters, [&](const auto& entry) {
        return matchesPort(entry.first, bitmap);
    });
    return it == rasters.end() ? nullptr : it->first;
}

bool isWindowRaster(const PixMap* map)
{
    return enabled && rasterForPixels(*map) != rasters.end();
}

void clipWindowRaster(RgnHandle region, const PixMap& pixmap)
{
    auto clip = NewRgn();
    RectRgn(clip, &pixmap.bounds);
    SectRgn(region, clip, region);
    DisposeRgn(clip);
    if(!EmptyRgn(region))
        prepareWindowRaster(pixmap, (*region)->rgnBBox);
}

void damageWindowRaster(const PixMap& pixmap, const Rect& rect)
{
    if(!enabled)
        return;
    const auto it = rasterForPixels(pixmap);
    if(it == rasters.end())
        return;
    auto& raster = it->second;
    auto clipped = intersect(offset(rectOf(rect), raster.bounds.left - pixmap.bounds.left,
                                   raster.bounds.top - pixmap.bounds.top), raster.bounds);
    if(!valid(clipped))
        return;
    markDirty(raster, clipped);
    flushWindowFrontend();
}

std::optional<WindowRect> takeWindowRasterDamage(WindowPtr window)
{
    const auto it = rasters.find(window);
    if(it == rasters.end() || !it->second.dirty)
        return std::nullopt;
    auto& raster = it->second;
    const auto bounds = screenBounds(window, raster);
    const auto dirty = offset(*raster.dirty, bounds.left - raster.bounds.left, bounds.top - raster.bounds.top);
    raster.dirty.reset();
    return dirty;
}

void readWindowRaster(WindowPtr window, WindowRect rect, std::vector<uint32_t>& pixels)
{
    pixels.assign(size_t(rect.right - rect.left) * (rect.bottom - rect.top), 0);
    const auto it = rasters.find(window);
    if(it == rasters.end() || !it->second.data)
        return;
    const auto& raster = it->second;
    const auto bounds = screenBounds(window, raster);
    const auto clip = intersect(rect, bounds);
    for(int y = clip.top; y < clip.bottom; ++y)
        for(int x = clip.left; x < clip.right; ++x)
        {
            const auto c = decode(raster, x - bounds.left + raster.bounds.left,
                                  y - bounds.top + raster.bounds.top);
            pixels[size_t(y - rect.top) * (rect.right - rect.left) + x - rect.left]
                = 0xff000000u | (uint32_t(c.red) >> 8) << 16 | (uint32_t(c.green) >> 8) << 8
                  | (uint32_t(c.blue) >> 8);
        }
}

std::optional<RGBColor> readWindowPortPixel(GrafPtr port, int h, int v)
{
    if(!enabled || PORT_BASEADDR(port) != PIXMAP_BASEADDR(GD_PMAP(LM(MainDevice))))
        return std::nullopt;
    const auto w = port == wmgr_port || port == LM(WMgrPort) ? managerWindow : port;
    const auto it = rasters.find(w);
    if(it == rasters.end() || !it->second.data)
        return std::nullopt;
    const auto& raster = it->second;
    const auto bounds = offset(screenBounds(w, raster), PORT_BOUNDS(port).left, PORT_BOUNDS(port).top);
    if(h < bounds.left || h >= bounds.right || v < bounds.top || v >= bounds.bottom)
        return RGBColor{};
    const int x = h - PORT_BOUNDS(port).left;
    const int y = v - PORT_BOUNDS(port).top;
    const bool imported = importScreenRect({y, x, y + 1, x + 1});
    const auto colour = decode(raster, h - bounds.left + raster.bounds.left, v - bounds.top + raster.bounds.top);
    if(imported)
        flushWindowFrontend();
    return colour;
}

}
