# V2.1.1 PyTorch CUDA 12.8.1 — Windows Driver Hint

This note documents the read-only NVIDIA driver hint used by the V2.1.1 Windows UI. It does not install/update a driver, initialize CUDA, select a GPU, or gate the native Vulkan engines.

## Exact PyTorch build

`build_windows.ps1` pins:

- `torch==2.11.0+cu128`
- `torchvision==0.26.0+cu128`

The official PyTorch v2.11.0 release support matrix lists CUDA **12.8.1** for Linux x86_64 and Windows builds. The v2.11.0 CUDA install script installs the 12.8.1 toolkit line.

Sources:
- https://github.com/pytorch/pytorch/blob/v2.11.0/RELEASE.md#pytorch-cuda-support-matrix
- https://github.com/pytorch/pytorch/blob/v2.11.0/.ci/docker/common/install_cuda.sh
- https://pytorch.org/get-started/previous-versions/

## Windows driver thresholds

NVIDIA CUDA 12.8.1 Release Notes, Tables 2 and 3, distinguish two different thresholds:

| Meaning | Windows driver |
|---|---:|
| CUDA 12.x minor-version compatibility floor | 528.33 |
| CUDA 12.8 Update 1 toolkit driver version | 572.61 |

The 528.33 threshold permits CUDA 12.x minor-version compatibility with feature limitations; it is not equivalent to the full toolkit driver version and does not prove that every PyTorch operation or library initializes successfully. For the CUDA 12.8.1 Update 1 toolkit driver level, use 572.61.

The older 570.65 figure belongs to the CUDA 12.8.0 release-notes table and is not the Windows driver level listed for the CUDA 12.8.1 Update 1 line used by this PyTorch 2.11 build.

Source:
- https://docs.nvidia.com/cuda/archive/12.8.1/cuda-toolkit-release-notes/index.html

## UI classification

- Below 528.33: below the documented CUDA 12.x Windows minor-compatibility floor.
- 528.33 through 572.60: minor-compatibility range only; the UI advises testing the actual PyTorch CUDA runtime.
- 572.61 and later: meets the CUDA 12.8.1 Update 1 toolkit driver version; the UI still does not claim that CUDA initialized.

The probe reads `nvidia-smi --query-gpu=name,driver_version` only. It does not import PyTorch or call CUDA APIs.

## Separate native engines

Real-ESRGAN, Waifu2x and Real-CUGAN use their configured NCNN/Vulkan path; Anime4KCPP uses its configured native backend. The PyTorch CUDA hint must never disable or misclassify these native engines. Their actual adapter/device use remains a separate runtime diagnostic.

No driver is downloaded or changed by this feature. No V1, accepted V2 or GFPGAN implementation is modified.
