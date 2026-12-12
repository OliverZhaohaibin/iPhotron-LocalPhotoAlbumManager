// Diagnostic only. Read a desktop scanline and its compositor timestamp from DXGI.
#include <windows.h>
#include <d3d11.h>
#include <dxgi1_2.h>
#include <wrl/client.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>

using Microsoft::WRL::ComPtr;

int main(int argc, char **argv)
{
    if (argc < 3 || argc > 5) return 2;
    const bool rgb_signature = argc == 5 && std::strcmp(argv[4], "--pixels") == 0;
    if (argc == 5 && !rgb_signature) return 2;
    SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    const LONG x = std::strtol(argv[1], nullptr, 10);
    const LONG y = std::strtol(argv[2], nullptr, 10);
    const LONG width = argc >= 4 ? std::strtol(argv[3], nullptr, 10) : 1;
    if (width <= 0) return 2;
    ComPtr<IDXGIFactory1> factory;
    if (FAILED(CreateDXGIFactory1(IID_PPV_ARGS(&factory)))) return 3;
    ComPtr<IDXGIAdapter1> adapter;
    ComPtr<IDXGIOutput1> output;
    DXGI_OUTPUT_DESC monitor{};
    for (UINT a = 0; factory->EnumAdapters1(a, adapter.ReleaseAndGetAddressOf()) == S_OK; ++a) {
        ComPtr<IDXGIOutput> current;
        for (UINT i = 0; adapter->EnumOutputs(i, current.ReleaseAndGetAddressOf()) == S_OK; ++i) {
            if (FAILED(current->GetDesc(&monitor)) || !monitor.AttachedToDesktop) continue;
            if (PtInRect(&monitor.DesktopCoordinates, POINT{x, y}) && SUCCEEDED(current.As(&output))) break;
        }
        if (output) break;
    }
    if (!output || (monitor.Rotation != DXGI_MODE_ROTATION_IDENTITY && monitor.Rotation != DXGI_MODE_ROTATION_UNSPECIFIED)) {
        std::fprintf(stderr, "No matching output at %ld,%ld (rotation %d)\n", x, y, monitor.Rotation);
        return 4;
    }
    if (width > monitor.DesktopCoordinates.right - x) return 4;
    ComPtr<ID3D11Device> device;
    ComPtr<ID3D11DeviceContext> context;
    if (FAILED(D3D11CreateDevice(adapter.Get(), D3D_DRIVER_TYPE_UNKNOWN, nullptr, 0, nullptr, 0,
                                 D3D11_SDK_VERSION, &device, nullptr, &context))) return 5;
    ComPtr<IDXGIOutputDuplication> capture;
    const auto duplicate_status = output->DuplicateOutput(device.Get(), &capture);
    if (FAILED(duplicate_status)) {
        std::fprintf(stderr, "DuplicateOutput failed: 0x%08lx\n", static_cast<unsigned long>(duplicate_status));
        return 6;
    }
    D3D11_TEXTURE2D_DESC desc{};
    desc.Width = UINT(width);
    desc.Height = desc.MipLevels = desc.ArraySize = desc.SampleDesc.Count = 1;
    desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    desc.Usage = D3D11_USAGE_STAGING;
    desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
    ComPtr<ID3D11Texture2D> staging;
    if (FAILED(device->CreateTexture2D(&desc, nullptr, &staging))) return 7;
    LARGE_INTEGER frequency{};
    QueryPerformanceFrequency(&frequency);
    const auto px = UINT(x - monitor.DesktopCoordinates.left);
    const auto py = UINT(y - monitor.DesktopCoordinates.top);
    const D3D11_BOX sample{px, py, 0, px + UINT(width), py + 1, 1};
    for (;;) {
        DXGI_OUTDUPL_FRAME_INFO frame_info{};
        ComPtr<IDXGIResource> frame;
        const HRESULT result = capture->AcquireNextFrame(80, &frame_info, &frame);
        if (result == DXGI_ERROR_WAIT_TIMEOUT) continue;
        if (FAILED(result)) return 8;
        ComPtr<ID3D11Texture2D> desktop;
        if (frame_info.LastPresentTime.QuadPart && SUCCEEDED(frame.As(&desktop))) {
            context->CopySubresourceRegion(staging.Get(), 0, 0, 0, 0, desktop.Get(), 0, &sample);
            D3D11_MAPPED_SUBRESOURCE mapped{};
            if (SUCCEEDED(context->Map(staging.Get(), 0, D3D11_MAP_READ, 0, &mapped))) {
                const auto *pixels = static_cast<const unsigned char *>(mapped.pData);
                const auto *center = pixels + (width / 2) * 4;
                const double time = double(frame_info.LastPresentTime.QuadPart) / double(frequency.QuadPart);
                if (rgb_signature) {
                    std::printf("%.9f %u", time, frame_info.AccumulatedFrames);
                    for (int i = 0; i < 5; ++i) {
                        const auto *p = pixels + ((width - 1) * i / 4) * 4;
                        std::printf(" %d %d %d", int(p[2]), int(p[1]), int(p[0]));
                    }
                } else {
                    std::printf("%.9f %d %d %d", time, int(center[2]), int(center[1]), int(center[0]));
                }
                if (argc == 4) {
                    // Track the three synthetic thumbnails through their colored centerline.
                    LONG first[] = {-1, -1, -1}, last[] = {-1, -1, -1};
                    for (LONG i = 0; i < width; ++i) {
                        const auto *p = pixels + i * 4;
                        int channel = -1;
                        if (p[2] >= 247 && p[1] <= 8 && p[0] >= 247) channel = 0;
                        if (p[2] <= 8 && p[1] >= 247 && p[0] >= 247) channel = 1;
                        if (p[2] >= 247 && p[1] >= 247 && p[0] <= 8) channel = 2;
                        if (channel < 0) continue;
                        if (first[channel] < 0) first[channel] = i;
                        last[channel] = i + 1;
                    }
                    for (int i = 0; i < 3; ++i) std::printf(" %ld %ld", first[i], last[i]);
                }
                std::putchar('\n');
                std::fflush(stdout);
                context->Unmap(staging.Get(), 0);
            }
        }
        capture->ReleaseFrame();
    }
}
