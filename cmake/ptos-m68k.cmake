set(CMAKE_SYSTEM_PROCESSOR m68k)
set(ptos_triple m68k-unknown-ptos-prgelf)
# MMU hosts have CAS. Use soft-float and the ABI-compatible hosted C++
# headers from the SDK's default multilib, where SDK 1.0.7 installs them.
set(CMAKE_C_FLAGS_INIT "-m68020-60 -msoft-float")
set(CMAKE_CXX_FLAGS_INIT "-m68020-60 -msoft-float -imultilib .")
include("${CMAKE_CURRENT_LIST_DIR}/ptos-sdk.cmake")
