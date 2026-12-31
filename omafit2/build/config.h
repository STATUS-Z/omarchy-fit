// SPDX-License-Identifier: Apache-2.0

#pragma once

#include <string_view>

constexpr std::string_view GIT_COMMIT        = "8a6e0ab";
constexpr std::string_view COMPILER          = "c++";
constexpr std::string_view COMPILER_VERSION  = "16.2.1";
constexpr std::string_view CONFIGURE_COMMAND = "cmake -DBTOP_STATIC=OFF -DBTOP_GPU=ON";
