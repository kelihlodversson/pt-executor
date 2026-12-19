# Use syn68k's runtime build rules with the native syngen target.
add_subdirectory(syn68k/runtime)
target_include_directories(syn68k PRIVATE "${PROJECT_SOURCE_DIR}/syn68k")
if(PARAMAC_PTOS AND (NOT CMAKE_BUILD_TYPE OR CMAKE_BUILD_TYPE STREQUAL Debug))
    # Guest callbacks can re-enter the interpreter on the same native stack.
    set_source_files_properties("${CMAKE_CURRENT_BINARY_DIR}/syn68k/runtime/syn68k.c"
        TARGET_DIRECTORY syn68k PROPERTIES COMPILE_OPTIONS -O1)
endif()
if(PARAMAC_PTOS AND CMAKE_SYSTEM_PROCESSOR STREQUAL x86_64)
    # syn68k otherwise treats __x86_64__ as evidence of 64-bit pointers.
    target_compile_definitions(syn68k PUBLIC SIZEOF_CHAR_P=${CMAKE_SIZEOF_VOID_P})
elseif(PARAMAC_PTOS AND CMAKE_SYSTEM_PROCESSOR STREQUAL arm)
    # ExitToShell throws through the interpreter's C frames on ARM EHABI.
    target_compile_options(syn68k PRIVATE -funwind-tables)
endif()
if(MSVC)
    if(NOT CMAKE_CROSSCOMPILING)
        target_compile_options(syngen PRIVATE /we4311 /we4312)
    endif()
    target_compile_options(syn68k PRIVATE /we4311 /we4312)
endif()

# PowerCore's upstream build also creates the generator and standalone test
# programs. The runtime only needs the core and its generated source tables.
set(powercore_sources "${PROJECT_SOURCE_DIR}/PowerCore/src")
set(powercore_generated "${CMAKE_CURRENT_BINARY_DIR}/PowerCore")
file(MAKE_DIRECTORY "${powercore_generated}")
set(powercore_tables)
foreach(table IN ITEMS interpret1 disass interpret2 insnnames)
    list(APPEND powercore_tables "${powercore_generated}/generated.${table}.h")
endforeach()
add_custom_command(
    OUTPUT ${powercore_tables}
    COMMAND $<TARGET_FILE:powergenerator> "${powercore_sources}/powerpc.ppcdef"
    DEPENDS powergenerator "${powercore_sources}/powerpc.ppcdef"
    WORKING_DIRECTORY "${powercore_generated}"
    VERBATIM)
add_library(PowerCore "${powercore_sources}/PowerCore.cc"
    "${powercore_sources}/PowerCoreTemplate.cc" ${powercore_tables})
target_include_directories(PowerCore PUBLIC PowerCore/include PRIVATE "${powercore_generated}")
if(PARAMAC_PTOS AND CMAKE_SYSTEM_PROCESSOR STREQUAL m68k)
    target_compile_definitions(PowerCore PRIVATE BIGENDIAN)
endif()
