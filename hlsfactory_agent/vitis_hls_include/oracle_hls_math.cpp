// hlsfactory harness file, not part of Vitis. Oracle build only.
// hls_math.h declares the float and double hls:: math functions; Vitis links its own simulation library for
// them. The oracle has no such library, so libm stands behind the same names (the translated testbench uses
// libm for these calls too). Linked only when the plain build fails on an undefined hls:: symbol.
#include "hls_math.h"

#define ORACLE_F1(n) \
  double n(double x) { return std::n(x); } \
  float n(float x) { return std::n(x); } \
  float n##f(float x) { return std::n(x); }
#define ORACLE_F2(n) \
  double n(double x, double y) { return std::n(x, y); } \
  float n(float x, float y) { return std::n(x, y); } \
  float n##f(float x, float y) { return std::n(x, y); }
#define ORACLE_TEST(n) \
  int n(double x) { return std::n(x); } \
  int n(float x) { return std::n(x); } \
  int n##f(float x) { return std::n(x); }

namespace hls {
ORACLE_F1(fabs) ORACLE_F1(ceil) ORACLE_F1(floor) ORACLE_F1(trunc) ORACLE_F1(round) ORACLE_F1(rint) ORACLE_F1(nearbyint)
ORACLE_F1(sin) ORACLE_F1(cos) ORACLE_F1(tan) ORACLE_F1(asin) ORACLE_F1(acos) ORACLE_F1(atan)
ORACLE_F1(sinh) ORACLE_F1(cosh) ORACLE_F1(tanh) ORACLE_F1(asinh) ORACLE_F1(acosh) ORACLE_F1(atanh)
ORACLE_F1(exp) ORACLE_F1(exp2) ORACLE_F1(expm1) ORACLE_F1(log) ORACLE_F1(log2) ORACLE_F1(log10) ORACLE_F1(log1p) ORACLE_F1(logb)
ORACLE_F1(sqrt) ORACLE_F1(cbrt) ORACLE_F1(erf) ORACLE_F1(erfc) ORACLE_F1(lgamma) ORACLE_F1(tgamma)
ORACLE_F2(pow) ORACLE_F2(atan2) ORACLE_F2(hypot) ORACLE_F2(fmod) ORACLE_F2(remainder) ORACLE_F2(fmax) ORACLE_F2(fmin)
ORACLE_F2(fdim) ORACLE_F2(copysign) ORACLE_F2(nextafter)
ORACLE_TEST(isnan) ORACLE_TEST(isinf) ORACLE_TEST(isfinite) ORACLE_TEST(isnormal) ORACLE_TEST(signbit)

double abs(double x) { return std::fabs(x); }
float abs(float x) { return std::fabs(x); }
float absf(float x) { return std::fabs(x); }
double recip(double x) { return 1.0 / x; }
float recip(float x) { return 1.0f / x; }
float recipf(float x) { return 1.0f / x; }
double rsqrt(double x) { return 1.0 / std::sqrt(x); }
float rsqrt(float x) { return 1.0f / std::sqrt(x); }
float rsqrtf(float x) { return 1.0f / std::sqrt(x); }
double divide(double x, double y) { return x / y; }
float divide(float x, float y) { return x / y; }
float dividef(float x, float y) { return x / y; }
double fma(double x, double y, double z) { return std::fma(x, y, z); }
float fma(float x, float y, float z) { return std::fma(x, y, z); }
float fmaf(float x, float y, float z) { return std::fma(x, y, z); }
double ldexp(double x, int e) { return std::ldexp(x, e); }
float ldexp(float x, int e) { return std::ldexp(x, e); }
float ldexpf(float x, int e) { return std::ldexp(x, e); }
double frexp(double x, int* e) { return std::frexp(x, e); }
float frexp(float x, int* e) { return std::frexp(x, e); }
float frexpf(float x, int* e) { return std::frexp(x, e); }
double modf(double x, double* i) { return std::modf(x, i); }
float modf(float x, float* i) { return std::modf(x, i); }
float modff(float x, float* i) { return std::modf(x, i); }
}  // namespace hls
