cmake_minimum_required(VERSION 3.20)
project(ADLiveLink VERSION 2.0.0 LANGUAGES CXX)

add_library(ADLiveLink INTERFACE)
add_library(ADLiveLink::ADLiveLink ALIAS ADLiveLink)

target_include_directories(ADLiveLink INTERFACE
    $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/cpp/include>
    $<INSTALL_INTERFACE:include>
)
target_compile_features(ADLiveLink INTERFACE cxx_std_20)

if(WIN32)
    target_link_libraries(ADLiveLink INTERFACE ws2_32)
endif()
