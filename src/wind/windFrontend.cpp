#include <base/common.h>
#include <MenuMgr.h>
#include <wind/wind.h>
#include <wind/windFrontend.h>
#include <quickdraw/cquick.h>
#include <quickdraw/region.h>
#include <quickdraw/windowRaster.h>
#include <util/macstrings.h>
#include <vdriver/dirtyrect.h>

#include <algorithm>
#include <chrono>
#include <exception>
#include <optional>
#include <unordered_map>

namespace Executor
{
namespace
{

struct WindowIdentity
{
    WindowId id;
    bool palette = false;
};

// The guest Window Manager and this publisher both run on the emulator thread.
std::shared_ptr<WindowFrontend> frontend;
std::shared_ptr<const WindowFrame> previousFrame;
std::unordered_map<WindowPeek, WindowIdentity> identities;
std::vector<WindowSurface> menus;
std::optional<WindowSurface> dragOutline;
DirtyRects screenDamage;
std::chrono::steady_clock::time_point nextScreenImport;
WindowId nextId = 1;
WindowId menuBarId = 0;
unsigned updateDepth = 0;
unsigned layoutDepth = 0;
bool windowManagerReady = false;
bool menuBarDrawn = false;
WindowPtr modalWindow = nullptr;

bool nonempty(WindowRect rect)
{
    return rect.left < rect.right && rect.top < rect.bottom;
}

WindowRect windowRect(const Rect& rect)
{
    return {rect.top, rect.left, rect.bottom, rect.right};
}

WindowRegion copyRegion(RgnHandle region)
{
    if(!region || !*region)
        return {};
    const WindowRect bounds = windowRect(RGN_BBOX(region));
    if(!nonempty(bounds))
        return {};
    if(RGN_SMALL_P(region))
        return {bounds};

    WindowRegion result;
    const auto append = [&](int left, int top, int right, int bottom) {
        WindowRect rect{top, left, bottom, right};
        if(nonempty(rect))
            result.push_back(rect);
    };
    const auto* data = RGN_DATA(region);
    if(RGN_SPECIAL_P(region))
    {
        // Special blitter regions store complete rows of native x pairs.
        auto* row = data;
        const auto* end = data + (RGN_SIZE(region) - RGN_SMALL_SIZE) / sizeof(*data);
        while(row != end && CW_RAW(*row) != RGN_STOP)
        {
            const auto* first = row + 1;
            const auto* separator = std::find(first, end, RGN_STOP);
            if(separator == end || separator + 1 == end)
                break;
            const int top = CW_RAW(*row);
            row = separator + 1;
            const int bottom = std::min<int>(CW_RAW(*row), bounds.bottom);
            for(auto* pair = first; separator - pair >= 2; pair += 2)
                append(pair[0], top, pair[1], bottom);
        }
    }
    else
    {
        const auto* coordinates = reinterpret_cast<const GUEST<int16_t>*>(data);
        forEachRect(coordinates, append);
    }
    return result;
}

WindowSurface rectangularSurface(WindowId id, WindowRole role, WindowRect bounds)
{
    return {id, role, true, false, {}, bounds, {bounds}, {bounds}, {}};
}

WindowSurface snapshotWindow(WindowPeek window)
{
    auto [it, inserted] = identities.try_emplace(window, WindowIdentity{nextId});
    if(inserted)
        ++nextId;
    const WindowIdentity identity = it->second;

    WindowRole role = WindowRole::application;
    if(WINDOW_KIND(window) == dialogKind)
        role = WindowRole::dialog;
    else if(identity.palette)
        role = WindowRole::palette;

    WindowRect bounds = windowRect(PORT_RECT(window));
    const int left = PORT_BOUNDS(window).left;
    const int top = PORT_BOUNDS(window).top;
    bounds.left -= left;
    bounds.right -= left;
    bounds.top -= top;
    bounds.bottom -= top;

    const bool visible = WINDOW_VISIBLE(window);
    return {identity.id, role, visible, visible && WINDOW_HILITED(window),
            toUnicode(PascalStringView(*WINDOW_TITLE(window))), bounds,
            copyRegion(WINDOW_STRUCT_REGION(window)), copyRegion(WINDOW_CONT_REGION(window)),
            copyRegion(WINDOW_UPDATE_REGION(window))};
}

void disconnect() noexcept
{
    frontend.reset();
    previousFrame.reset();
    screenDamage.clear();
    nextScreenImport = {};
}

void publish() noexcept
{
    if(updateDepth || !frontend)
        return;
    try
    {
        auto frame = std::make_shared<WindowFrame>();
        if(windowManagerReady)
        {
            if(dragOutline)
                frame->surfaces.push_back(*dragOutline);
            frame->surfaces.insert(frame->surfaces.end(), menus.rbegin(), menus.rend());
            const auto bar = WindowRect{0, 0, LM(MBarHeight), qdGlobals().screenBits.bounds.right};
            if(nonempty(bar))
            {
                if(!menuBarId)
                    menuBarId = nextId++;
                auto surface = rectangularSurface(menuBarId, WindowRole::menuBar, bar);
                surface.visible = menuBarDrawn;
                frame->surfaces.push_back(std::move(surface));
            }
            for(WindowPeek w = LM(WindowList); w; w = WINDOW_NEXT_WINDOW(w))
            {
                auto surface = snapshotWindow(w);
                if(surface.visible)
                    if(auto damage = takeWindowRasterDamage((WindowPtr)w))
                        frame->damage.push_back({surface.id, {*damage}});
                frame->surfaces.push_back(std::move(surface));
            }
        }

        const auto changed = screenDamage.getAndClear();
        for(const auto& surface : frame->surfaces)
        {
            if(!surface.visible)
                continue;
            if(windowRastersEnabled() && surface.role != WindowRole::menu && surface.role != WindowRole::menuBar)
                continue;
            WindowRegion damage;
            for(auto rect : surface.structure)
                for(auto dirty : changed)
                {
                    WindowRect clipped{std::max(rect.top, dirty.top), std::max(rect.left, dirty.left),
                                       std::min(rect.bottom, dirty.bottom), std::min(rect.right, dirty.right)};
                    if(nonempty(clipped))
                        damage.push_back(clipped);
                }
            if(!damage.empty())
                frame->damage.push_back({surface.id, std::move(damage)});
        }

        if(windowManagerReady)
            projectLegacyScreen(*frame, previousFrame.get());
        if(frame->damage.empty() && previousFrame && frame->surfaces == previousFrame->surfaces)
            return;
        if(frontend->present(frame))
            previousFrame = std::move(frame);
        else
            disconnect();
    }
    catch(...)
    {
        // Allocation or frontend failure must not change the result of a trap.
        disconnect();
    }
}

}

void setWindowFrontend(std::shared_ptr<WindowFrontend> observer)
{
    disconnect();
    frontend = std::move(observer);
    if(windowManagerReady)
        publish();
}

WindowUpdateScope::WindowUpdateScope(Kind kind) noexcept
    : observing_(bool(frontend)), layout_(observing_ && kind == layout)
{
    if(layout_)
    {
        importLegacyScreen();
        ++layoutDepth;
    }
    if(observing_)
        ++updateDepth;
}

WindowUpdateScope::~WindowUpdateScope()
{
    if(!observing_)
        return;
    if(layout_)
        --layoutDepth;
    --updateDepth;
    if(!windowManagerReady || !std::uncaught_exceptions())
        publish();
}

ModalWindowScope::ModalWindowScope(WindowPtr window) noexcept : previous_(modalWindow)
{
    modalWindow = window;
}

ModalWindowScope::~ModalWindowScope()
{
    modalWindow = previous_;
}

void resetWindowFrontend(bool ready) noexcept
{
    resetWindowRasters();
    identities.clear();
    menus.clear();
    dragOutline.reset();
    screenDamage.clear();
    nextScreenImport = {};
    menuBarId = 0;
    menuBarDrawn = false;
    windowManagerReady = ready;
    publish();
}

void windowFrontendCreated(WindowPeek window, INTEGER procId) noexcept
{
    if(!frontend)
        return;
    try
    {
        // The classic floating window variants use WDEF 124.
        identities.insert_or_assign(window, WindowIdentity{nextId++, (procId >> 4) == 124});
    }
    catch(...)
    {
        disconnect();
    }
}

void windowFrontendClosed(WindowPtr window) noexcept
{
    identities.erase((WindowPeek)window);
}

void windowFrontendDamage(WindowRect rect) noexcept
{
    if(!frontend || !windowManagerReady)
        return;
    if(windowRastersEnabled())
    {
        if(!frontend->retainsMenus())
            return;
        // Retained windows have their own damage. Desktop QuickDraw pixels
        // still feed the bar and menu layers on the next event boundary.
        if(menuBarDrawn && rect.top < LM(MBarHeight))
            screenDamage.add(rect.top, rect.left, std::min<int>(rect.bottom, LM(MBarHeight)), rect.right);
        for(const auto& menu : menus)
            for(auto bounds : menu.structure)
                screenDamage.add(std::max(rect.top, bounds.top), std::max(rect.left, bounds.left),
                                 std::min(rect.bottom, bounds.bottom), std::min(rect.right, bounds.right));
        return;
    }
    screenDamage.add(rect.top, rect.left, rect.bottom, rect.right);
    publish();
}

void flushWindowFrontend() noexcept
{
    publish();
}

void flushWindowFrontendScreenDamage() noexcept
{
    if(updateDepth || !frontend)
        return;
    bool imported = false;
    if(windowRastersEnabled())
    {
        const auto now = std::chrono::steady_clock::now();
        if(now >= nextScreenImport)
        {
            // Tight Toolbox event loops can poll much faster than the display.
            imported = importLegacyScreen();
            nextScreenImport = std::chrono::steady_clock::now() + std::chrono::milliseconds(16);
        }
    }
    if(imported || !screenDamage.empty())
        publish();
}

bool windowFrontendCanReadScreen() noexcept
{
    return frontend && windowManagerReady && layoutDepth == 0;
}

WindowPtr windowForFrontendId(WindowId id) noexcept
{
    const auto it = std::ranges::find_if(identities, [id](const auto& entry) {
        return entry.second.id == id;
    });
    return it == identities.end() ? nullptr : (WindowPtr)it->first;
}

WindowId modalWindowFrontendId() noexcept
{
    const auto it = identities.find((WindowPeek)modalWindow);
    return it != identities.end() ? it->second.id : 0;
}

bool windowFrontendCanActivate() noexcept
{
    return windowManagerReady && updateDepth == 0;
}

void readWindowFrontendPixels(WindowId id, WindowRect rect, std::vector<uint32_t>& pixels)
{
    readWindowRaster(windowForFrontendId(id), rect, pixels);
}

void windowFrontendDrawnMenuBar() noexcept
{
    menuBarDrawn = true;
    if(frontend && windowManagerReady && (!windowRastersEnabled() || frontend->retainsMenus()))
        screenDamage.add(0, 0, LM(MBarHeight), qdGlobals().screenBits.bounds.right);
}

void windowFrontendOpenMenu(Rect bounds) noexcept
{
    if(!frontend || !windowManagerReady)
        return;
    try
    {
        importLegacyScreen();
        const auto outer = windowRect(bounds);
        auto menu = rectangularSurface(nextId++, WindowRole::menu, outer);
        // The standard MBDF draws the expanded border plus a one-pixel
        // shadow. Leave the two uncovered corners transparent.
        menu.structure = {{outer.top, outer.left, outer.bottom - 1, outer.right - 1},
                          {outer.top + 3, outer.right - 1, outer.bottom, outer.right},
                          {outer.bottom - 1, outer.left + 3, outer.bottom, outer.right - 1}};
        menus.push_back(std::move(menu));
        publish();
    }
    catch(...)
    {
        disconnect();
    }
}

void windowFrontendCloseMenu() noexcept
{
    if(!menus.empty())
    {
        importLegacyScreen();
        menus.pop_back();
    }
    publish();
}

void windowFrontendDragOutline(RgnHandle outline) noexcept
{
    if(!frontend || !windowManagerReady)
        return;
    try
    {
        if(outline)
        {
            if(!dragOutline)
                dragOutline = WindowSurface{nextId++, WindowRole::dragOutline};
            dragOutline->contentBounds = windowRect(RGN_BBOX(outline));
            dragOutline->structure = copyRegion(outline);
            dragOutline->content = dragOutline->structure;
        }
        else
            dragOutline.reset();
        publish();
    }
    catch(...)
    {
        disconnect();
    }
}

bool windowFrontendRetainsTrackingOutline() noexcept
{
    return frontend && windowManagerReady && frontend->retainsTrackingOutline();
}

bool windowFrontendGrowOutline(Rect bounds) noexcept
{
    if(!windowFrontendRetainsTrackingOutline())
        return false;
    try
    {
        const auto [top, left, bottom, right] = windowRect(bounds);
        const WindowRect outer{top - 19, left - 1, bottom + 1, right + 1};
        WindowRegion lines = {
            {outer.top, outer.left, outer.top + 1, outer.right},
            {outer.bottom - 1, outer.left, outer.bottom, outer.right},
            {outer.top + 1, outer.left, outer.bottom - 1, outer.left + 1},
            {outer.top + 1, outer.right - 1, outer.bottom - 1, outer.right},
            {top - 1, left, top, right},
            {bottom - 15, left, bottom - 14, right - 1},
            {top, right - 15, bottom - 1, right - 14},
        };
        if(!dragOutline)
            dragOutline = WindowSurface{nextId++, WindowRole::dragOutline};
        dragOutline->contentBounds = outer;
        dragOutline->structure = std::move(lines);
        publish();
        return true;
    }
    catch(...)
    {
        disconnect();
        return false;
    }
}

}
