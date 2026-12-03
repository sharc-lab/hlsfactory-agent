// Host-side helpers for a testbench translated to Altera HLS IP Gen (SYCL): one queue on the emulator,
// simulator or FPGA selector, USM allocation for the arrays the kernel reads or writes, and HLS_RUN to
// submit the kernel functor and wait for it. Written next to the design by the translation harness.
#pragma once
#include <sycl/sycl.hpp>
#include <sycl/ext/altera/fpga_extensions.hpp>

inline sycl::queue &hls_queue() {
#if FPGA_SIMULATOR
  static sycl::queue q(sycl::ext::altera::fpga_simulator_selector_v);
#elif FPGA_HARDWARE
  static sycl::queue q(sycl::ext::altera::fpga_selector_v);
#else
  static sycl::queue q(sycl::ext::altera::fpga_emulator_selector_v);
#endif
  return q;
}
// `T *a = hls_alloc<T>(N);` replaces `T a[N];` for an array the kernel touches; `hls_free(a)` at the end
template <class T> T *hls_alloc(size_t n) { return sycl::malloc_shared<T>(n, hls_queue()); }
template <class T> void hls_free(T *p) { sycl::free(p, hls_queue()); }
// `HLS_RUN(TopKernel, a, n, out);` replaces the call `top(a, n, out);`
#define HLS_RUN(Kernel, ...) hls_queue().single_task(Kernel{__VA_ARGS__}).wait()
