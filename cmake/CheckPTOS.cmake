include(CheckCXXSourceCompiles)

if(CMAKE_SYSTEM_PROCESSOR STREQUAL x86_64)
    set(ptos_abi "defined(__x86_64__) && defined(__ILP32__)")
    set(ptos_cxx_package ptos-cxx-x86-64)
elseif(CMAKE_SYSTEM_PROCESSOR STREQUAL arm)
    set(ptos_abi "defined(__arm__) && defined(__ARM_EABI__) && defined(__ARM_PCS_VFP)")
    set(ptos_cxx_package ptos-cxx-arm)
elseif(CMAKE_SYSTEM_PROCESSOR STREQUAL m68k)
    set(ptos_abi "defined(__m68k__) && __BYTE_ORDER__ == __ORDER_BIG_ENDIAN__")
    set(ptos_cxx_package ptos-cxx-m68k)
else()
    message(FATAL_ERROR "Unsupported ParaMac pTOS processor: ${CMAKE_SYSTEM_PROCESSOR}")
endif()

# Check the target ABI and link against the hosted runtime and signal API.
set(CMAKE_TRY_COMPILE_TARGET_TYPE EXECUTABLE)
string(CONFIGURE [=[
    #if !defined(__ptos__) || !(@ptos_abi@)
    #error Expected the configured native pTOS ABI
    #endif
    #include <chrono>
    #include <csignal>
    #include <filesystem>
    #include <span>
    #include <stdexcept>
    #include <thread>
    #include <sys/time.h>

    static_assert(sizeof(void*) == 4 && sizeof(long) == 4);

    extern "C" int main(int argc, char **argv)
    {
        if(argc == 0)
            return 1;
        struct itimerval timer;
        if(std::signal(SIGALRM, SIG_IGN) == SIG_ERR || getitimer(ITIMER_REAL, &timer))
            return 1;
        try
        {
            std::span args(argv, argc);
            std::error_code error;
            std::thread worker([&] {
                thread_local std::filesystem::path program;
                program = args.front();
                (void)std::chrono::steady_clock::now();
                (void)std::filesystem::status(program, error);
            });
            worker.join();
            if(error)
                throw std::runtime_error(error.message());
            return 0;
        }
        catch (const std::exception&)
        {
            return 1;
        }
    }
]=] ptos_check_source @ONLY)
check_cxx_source_compiles("${ptos_check_source}" PARAMAC_PTOS_HOSTED_CXX_LINKS)
if(NOT PARAMAC_PTOS_HOSTED_CXX_LINKS)
    message(FATAL_ERROR
        "The pTOS compiler cannot link the C++20 hosted runtime probe. "
        "Install SDK 1.0.7 or newer and its matching C++ component (${ptos_cxx_package} on Debian). "
        "See docs/ptos-m1.md.")
endif()
