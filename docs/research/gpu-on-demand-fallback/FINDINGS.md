---
title: GPU 按需降级四问 —— immich CUDA 镜像、jellyfin NVENC fallback、Flux valuesFrom、device plugin 归零
date: 2026-11-17
scope: 只读研究（上游源码 + 官方文档 + 本集群只读查询 + 两个本地复现实验），不含任何改动
sample: |
  immich-app/immich @ 1b6098c9（v3.2.0，即 apps/immich 里 release-cuda@sha256:2ae48a32… 的构建 revision）
  jellyfin/jellyfin @ v10.11.11 (1fbd8739)
  fluxcd/helm-controller @ v1.6.5 (37dce43a) + fluxcd/pkg @ chartutil/v1.27.2 (e6a5381e)
  kubernetes @ v1.35.10 (ae6fece6) / NVIDIA/k8s-device-plugin @ v0.20.1 (487d7a93)
  microsoft/onnxruntime @ v1.26.0 (8c546c37)
status: 研究结论，每条标注置信度；「查不到」= 没有一手来源能支撑
---
# 归档：这份研究的实现已于 2026-11-22 退役（ADR-0039，issue #326）。理由不是下列任何一条结论错了，
# 而是它们共同的前提——「降级到 CPU 形态能跑起来」——在集群里不成立：cp-1 缺席时 cp-0/cp-2 的内存
# requests 已到 97%，CPU 形态的 immich-ML（1200Mi）照样 Pending。保留下来的原因：§1/§2/§3 是关于上游
# 镜像、ORT fallback 和 Flux `valuesFrom` 监控的一手事实，与那套机制是否在跑无关，下次有人要做同样的
# 判断时可以直接引用。

# 结论速览

| # | 问题 | 结论 | 置信度 |
|---|------|------|--------|
| 1 | immich `release-cuda` 能否在无 GPU 节点跑 | **能，退化为 CPU 推理**；同一个 CUDA 镜像即可，不必换 `release` 镜像。ORT 在 Session 创建失败时会自动 fallback 到 `CPUExecutionProvider`（实测复现） | 高 |
| 2 | jellyfin 10.11 配了 NVENC 但无设备时会怎样 | **硬失败**：没有软件编码 fallback，ffmpeg 退出 → 转码会话死；**DirectPlay 完全不受影响** | 高 |
| 3 | Flux `valuesFrom` 内容变化是否触发 upgrade | **会，但只对被 watch 选中的对象**：helm-controller 的 `--watch-configs-label-selector` 默认是 `reconcile.fluxcd.io/watch=Enabled`，没这个 **label** 的 ConfigMap 永远不会触发 reconcile（只会等到 HelmRelease 自己的 `interval`）。`optional` 字段存在 | 高（见 §3 的「演练修正」） |
| 4 | GPU 掉总线后 `allocatable['nvidia.com/gpu']` | **allocatable → 0**（capacity 在 5 分钟 grace 内保留旧值 4，之后被删/置 0）；**已在跑的 GPU pod 不会被驱逐** | 高（有一处例外场景，见 §4.5） |

---

# 1. immich-machine-learning `release-cuda` 在没有 GPU 的节点上

## 结论

能在纯 CPU 节点上正常运行并做 CPU 推理。**不需要**把镜像换成 `release`（CPU 版）。

失败路径有三段，无论卡在哪一段，最终都落到 CPU：

1. CUDA 版镜像里装的是 `onnxruntime-gpu`，它 `get_available_providers()` **总是**把 `CUDAExecutionProvider` 列出来（那是编译期清单，不是设备探测），所以 immich 拼出来的 provider 列表必然含 CUDA；
2. 真正创建 CUDA EP 时若无驱动/设备，C++ 层抛 `EP Error`（`cudaSetDevice` 失败）；
3. ORT 的 Python `InferenceSession` 有**一次性 fallback**：捕获该错误后改用 `['CPUExecutionProvider']` 重建 session 并继续跑（`enable_fallback` 默认 True）。

## 出处与引文

**镜像身份（先钉住版本）**：`apps/immich/helmrelease.yaml:99-101` 钉的是
`ghcr.io/immich-app/immich-machine-learning:release-cuda@sha256:2ae48a3234d153a4c8a90abc490e069fa16f8d8da7e16aee5339b96f3ad750d4`。
该 digest 的 OCI index annotation 指向构建 revision `1b6098c9dbfffe978bec2d414606ed7a4c8e019a` /
`v3.2.0` / created `2026-09-10`（可复现命令见附录 A）。以下源码均按该 revision 引用。

- provider 列表是「编译期可用列表 ∩ 白名单」：
  [`machine-learning/immich_ml/sessions/ort.py:113-116`](https://github.com/immich-app/immich/blob/1b6098c9dbfffe978bec2d414606ed7a4c8e019a/machine-learning/immich_ml/sessions/ort.py#L113-L116)

  ```python
  def _providers_default(self) -> list[str]:
      available_providers = set(ort.get_available_providers())
      log.debug(f"Available ORT providers: {available_providers}")
      return [provider for provider in SUPPORTED_PROVIDERS if provider in available_providers]
  ```

- 白名单里 CUDA 第一、CPU 最后（所以 fallback 目标总在列表里）：
  [`machine-learning/immich_ml/models/constants.py:91-97`](https://github.com/immich-app/immich/blob/1b6098c9dbfffe978bec2d414606ed7a4c8e019a/machine-learning/immich_ml/models/constants.py#L91-L97)
  `SUPPORTED_PROVIDERS = ["CUDAExecutionProvider", "MIGraphXExecutionProvider", "OpenVINOExecutionProvider", "CoreMLExecutionProvider", "CPUExecutionProvider"]`

- CUDA 镜像 = `onnxruntime-gpu` + CUDA runtime 基础镜像：
  [`machine-learning/pyproject.toml:50-51`](https://github.com/immich-app/immich/blob/1b6098c9dbfffe978bec2d414606ed7a4c8e019a/machine-learning/pyproject.toml#L50-L51)
  （`cuda = ["onnxruntime-gpu>=1.23.2,<2"]`），
  [`machine-learning/Dockerfile:64-73`](https://github.com/immich-app/immich/blob/1b6098c9dbfffe978bec2d414606ed7a4c8e019a/machine-learning/Dockerfile#L64-L73)
  （`FROM nvidia/cuda:12.2.2-runtime-ubuntu22.04` + `libcudnn9-cuda-12=9.10.2.21-1`；注意 **CUDA runtime 基础镜像不含驱动 `libcuda.so.1`**，驱动只能由 CDI/toolkit 从宿主机注入）。
  锁定的 ORT 版本：`machine-learning/uv.lock:1430-1432` → `onnxruntime-gpu 1.26.0`。

- C++ 侧失败点（无设备时抛异常，不是静默）：
  [`onnxruntime/core/providers/cuda/cuda_execution_provider.cc:326-340`](https://github.com/microsoft/onnxruntime/blob/v1.26.0/onnxruntime/core/providers/cuda/cuda_execution_provider.cc#L326-L340)
  `CUDA_CALL_THROW(cudaSetDevice(info_.device_id));`
- C++ 侧「provider 库加载不出来」时只是 WARNING + 返回空（provider 被跳过）：
  [`onnxruntime/python/onnxruntime_pybind_state.cc:1075-1111`](https://github.com/microsoft/onnxruntime/blob/v1.26.0/onnxruntime/python/onnxruntime_pybind_state.cc#L1075-L1111)
  以及 [`onnxruntime/python/onnxruntime_pybind_module.cc:67-75`](https://github.com/microsoft/onnxruntime/blob/v1.26.0/onnxruntime/python/onnxruntime_pybind_module.cc#L67-L75)
  （`if (ep) { RegisterExecutionProvider(...) }` —— 创建不出来就不注册，不抛）。
- Python 侧 fallback（决定性的一段）：
  `onnxruntime/capi/onnxruntime_inference_collection.py:203-206`（`def __init__(self, enable_fallback: bool = True)`）+
  `:529-545`（建 session 失败时 `Falling back to {self._fallback_providers} and retrying`，只 fallback 一次）+
  `:321-331`（`run()` 期间的 `EPFail` 同样 fallback 一次）。
  同一文件在源码树的对应位置：<https://github.com/microsoft/onnxruntime/blob/v1.26.0/onnxruntime/python/onnxruntime_inference_collection.py>

## 实测（本机复现，无 `/dev/nvidia*`、无驱动）

用 **与镜像里完全相同的版本组合**（`onnxruntime-gpu==1.26.0` + `nvidia-cublas-cu12==12.2.5.6`、
`nvidia-cudnn-cu12==9.10.2.21`、`nvidia-cufft-cu12==11.0.8.103`、`nvidia-curand-cu12==10.3.3.141`、
`nvidia-cuda-nvrtc-cu12==12.2.140`、`nvidia-cuda-runtime-cu12==12.2.140`）跑 immich 的同款调用
（`ort.InferenceSession(path, providers=["CUDAExecutionProvider","CPUExecutionProvider"])`）：

```text
available: ['TensorrtExecutionProvider', 'CUDAExecutionProvider', 'CPUExecutionProvider']

--- providers: ['CUDAExecutionProvider', 'CPUExecutionProvider']
*************** EP Error ***************
EP Error ... CUDA failure 35: CUDA driver version is insufficient for CUDA runtime version ;
GPU=-1 ; ... file=.../cuda_execution_provider.cc ; line=336 ; expr=cudaSetDevice(info_.device_id);
 when using ['CUDAExecutionProvider', 'CPUExecutionProvider']
Falling back to ['CPUExecutionProvider'] and retrying.
****************************************
session OK; active providers: ['CPUExecutionProvider']
run OK: [[2.0, 2.0, 2.0]]
```

只给 `['CUDAExecutionProvider']` 也一样落回 CPU（CPU EP 是隐式兜底）。脚本见附录 B。
对照组（缺 `libcublasLt`/`libcudart` 时）走的是另一条路径：provider 库加载失败 → WARNING → 直接跳过 → CPU，同样不抛。

## 顺带确认

- **`MACHINE_LEARNING_DEVICE` 在 v3.2.0 里已不存在**。`immich_ml/config.py` 只剩 `device_id`（读 `MACHINE_LEARNING_DEVICE_ID`，默认 `"0"`），
  [`config.py:77-80`](https://github.com/immich-app/immich/blob/1b6098c9dbfffe978bec2d414606ed7a4c8e019a/machine-learning/immich_ml/config.py#L77-L80)；
  worker 级设备分配在 [`gunicorn_conf.py:6-12`](https://github.com/immich-app/immich/blob/1b6098c9dbfffe978bec2d414606ed7a4c8e019a/machine-learning/immich_ml/gunicorn_conf.py#L6-L12)（`MACHINE_LEARNING_DEVICE_IDS`）。
  即：**默认没有「设备」这一维度需要设**，provider 自动探测，CPU 永远在候选列表末尾 → 默认就是「CPU 可推理」。
  本仓库也没有设任何 `MACHINE_LEARNING_DEVICE*`：`apps/immich/configmap.yaml:22` 只有 `IMMICH_MACHINE_LEARNING_URL`。
- 官方文档（<https://docs.immich.app/features/ml-hardware-acceleration>）只写前提（驱动 ≥545、NVIDIA Container Toolkit、compute capability 5.2+）和
  「checking the logs … `Available ORT providers` containing … `CUDAExecutionProvider`」的验证方法；
  **文档没有任何一句说 `-cuda` 镜像离不开 GPU，也没有说必须换 CPU 镜像**。
- 冷启动代价（推理，不是事实）：CPU 上首次加载 `XLM-Roberta-Large-ViT-H-14` 很慢，`apps/immich/helmrelease.yaml:148-158` 的
  startupProbe 已有 60×10s 预算，纯 CPU 时建议重新评估这个预算。

---

# 2. jellyfin 10.11.x：encoding.xml 开了 NVENC，运行时没有 NVIDIA 设备

## 结论

**硬失败，没有软件编码 fallback。** 转码请求会真的把 `-c:v h264_nvenc` 交给 ffmpeg，ffmpeg 起不来/立刻退出，
该转码会话死掉，客户端播放失败。**DirectPlay（含 Remux/direct stream 的视频轨）完全不受影响**，因为它根本不经过 ffmpeg。

## 出处与引文

版本：`apps/jellyfin/helmrelease.yaml:2-6,51-52` 的 `ghcr.io/jpvenson/jellyfin.pgsql:10.11.11-1` 是「FROM 官方
jellyfin/jellyfin，只换数据层」的 fork，因此上游 `v10.11.11` 的编码逻辑即其行为（`1fbd8739`，
`SharedVersion.cs` → `AssemblyVersion("10.11.11")`）。

- **编码器选择只看「ffmpeg 有没有编译进这个 encoder」，不看设备是否存在**：
  [`MediaBrowser.Controller/MediaEncoding/EncodingHelper.cs:203-233`](https://github.com/jellyfin/jellyfin/blob/v10.11.11/MediaBrowser.Controller/MediaEncoding/EncodingHelper.cs#L203-L233)

  ```csharp
  if (hwType != HardwareAccelerationType.none
      && encodingOptions.EnableHardwareEncoding
      && codecMap.TryGetValue(hwType, out var preferredEncoder)
      && _mediaEncoder.SupportsEncoder(preferredEncoder))
  {
      return preferredEncoder;   // -> "h264_nvenc" / "hevc_nvenc"
  }
  return defaultEncoder;         // 只有以上条件不满足才回 libx264
  ```

  而 `SupportsEncoder` 只是「ffmpeg `-encoders` 列表里有没有」：
  [`MediaBrowser.MediaEncoding/Encoder/MediaEncoder.cs:359-375`](https://github.com/jellyfin/jellyfin/blob/v10.11.11/MediaBrowser.MediaEncoding/Encoder/MediaEncoder.cs#L359-L375)
  （`_encoders.Contains(encoder, …)` / `_hwaccels.Contains(hwaccel, …)`）。官方 ffmpeg 无论有没有 GPU 都带 nvenc，
  所以 `SupportsEncoder("h264_nvenc")` 恒为 true。
- **源码里根本没有 NVENC 的设备探测**：全仓只有 VAAPI 会读 render node 的驱动名
  （`MediaEncoder.cs:243-245` → `EncoderValidator.CheckVaapiDeviceByDriverName`，
  [`EncoderValidator.cs:402`](https://github.com/jellyfin/jellyfin/blob/v10.11.11/MediaBrowser.MediaEncoding/Encoder/EncoderValidator.cs#L402)）；
  搜不到任何 `/dev/nvidia`、`nvidia-smi`、`cuInit` 之类的前置检查。
- **没有任何「转码失败后换软件编码重试」的路径**。项目自己的 issue tracker 里有两条一手记录：
  - [#18538](https://github.com/jellyfin/jellyfin/issues/18538)（closed）标题即
    「mid-encode QSV 'device failed (-17)' kills the session — **no runtime fallback to software encoding**」，
    正文：「Even with the existing … fallback option enabled, a *mid-encode* device failure is not covered — the session simply dies.」
  - [#4389](https://github.com/jellyfin/jellyfin/issues/4389)（**open**）「[feature/bug] Implement (hardware)transcoder failover/prioritisation」
    —— 说明 10.x/12.x 都还没有 failover。
  代码侧的对应事实：`h264_nvenc` 一旦被选中就直接拼进 ffmpeg 参数，`GetH26xOrAv1Encoder` 之后再无第二道判断；
  ffmpeg 退出即 `TranscodingJob` 结束，客户端拿到的是断流。
- **「会 timeout」这个担心是错位的**：jellyfin 杀转码任务的判据是**客户端还在不在 ping**，不是编码耗时。
  [`MediaBrowser.MediaEncoding/Transcoding/TranscodeManager.cs:145-191`](https://github.com/jellyfin/jellyfin/blob/v10.11.11/MediaBrowser.MediaEncoding/Transcoding/TranscodeManager.cs#L145-L191)
  `PingTimeout` = 60 s（HLS）/ 10 s（Progressive），`OnTranscodeKillTimerStopped` 只在「距上次 ping 超过 PingTimeout」时
  `KillTranscodingJob`。所以慢编码不会因为「太慢」被杀，只会让客户端一直 buffer。
- **DirectPlay 不经过 ffmpeg**：官方文档
  <https://jellyfin.org/docs/general/post-install/transcoding/> —
  「Direct Play: Delivers the file without transcoding. There is no modification to the file and almost no additional load on the server.」
  代码侧：`Jellyfin.Api/Helpers/MediaInfoHelper.cs:265` 用 `streamInfo.PlayMethod == PlayMethod.DirectPlay` 决定
  `mediaSource.SupportsDirectPlay`，而 `FileStreamResponseHelpers.cs:151` 只在需要转码时才 `StartFfMpeg`。

## 1080p H.264→H.264 在 4 个共享 vCPU 上够不够（实测，非 immich/jellyfin 官方数据）

本机 4 vCPU（Intel CC150 @3.5GHz，ffmpeg n9.0.2），合成 1080p30 8 Mbps H.264 源，**H.264→H.264 软编**
（`-crf 23`，jellyfin 的默认 preset 就是 `veryfast`：`EncodingHelper.cs:1679` `EncoderPreset.auto => EncoderPreset.veryfast`）：

| preset | 结果 |
|---|---|
| veryfast | **83 fps ≈ 2.75× realtime**（rtime 10.9 s / 30 s 素材） |
| medium | 44 fps ≈ 1.46× realtime（rtime 20.6 s） |

结论：**1080p SDR 的 H.264→H.264，4 vCPU 用默认 preset 大约有 2.7 倍实时余量**，不会因为「编不动」而超时。
但这只是 1080p 单路 + 合成源：真实内容、字幕 burn-in、HDR→SDR tone-mapping、或 4K 会显著吃掉余量
（jellyfin 官方文档亦提醒 tone-mapping「may … no modern consumer CPUs can transcode in real time」，
<https://jellyfin.org/docs/general/post-install/transcoding/>）。
⚠ 这条是**本机代理测量**，不是本集群 cp-x 上的实测；「跑在本集群 3 节点上」的数字：**查不到**。

## 对方案的一个直接后果（推理，非事实）

`encoding.xml` 在 **PVC** 上（`apps/jellyfin/helmrelease.yaml:111-117`，`/config`），不在 git 里，
**HelmRelease 的 `values` / `valuesFrom` 无法把它改成 `HardwareAccelerationType: none`**。
所以「jellyfin 的无 GPU 形态」在现有机制下只有两种可能：(a) 去掉 `nvidia.com/gpu` 后接受「DirectPlay 正常、
转码全挂」；(b) 另行改写 PVC 里的 encoding.xml（CronJob 挂 `/config` 改文件 + reloader/重启）。

---

# 3. Flux helm-controller：`valuesFrom` 的 ConfigMap 变了会不会触发 upgrade

## 结论

**会。** 链路是两段：① helm-controller 直接 watch 被 `valuesFrom` 引用的 ConfigMap/Secret（内容变化即入队 reconcile）；
② reconcile 时把 values 重新合并、算 canonical digest，与上次成功动作的 snapshot digest 比对，不同 → `OutOfSync` → 走 Helm upgrade。
`valuesFrom[].optional` 字段存在（本集群 CRD 已确认）。

本集群版本：Flux distribution 钉 `2.9.x`（`clusters/home/flux-system/flux-instance.yaml:22-27`），
**live 实测 helm-controller `v1.6.5`**（`kubectl -n flux-system get deploy helm-controller`，
同批 kustomize-controller v1.9.6 / source-controller v1.9.6 / notification-controller v1.9.4 / flux-operator v0.62.1）。
HelmRelease CRD **只有 `v2` 一个版本，served+storage**（`kubectl get crd helmreleases.helm.toolkit.fluxcd.io`）。
参考：Flux 2.9.0 官方 install.yaml 里是 helm-controller `v1.6.1`
（<https://github.com/fluxcd/flux2/releases/download/v2.9.0/install.yaml>），本集群比它新 —— 2.9.x 允许 patch 级前进。

## 出处与引文

**① watch（变化即触发 reconcile）**
[`internal/controller/helmrelease_manager.go:82-100`](https://github.com/fluxcd/helm-controller/blob/v1.6.5/internal/controller/helmrelease_manager.go#L82-L100)
（把 HelmRelease 按 `valuesFrom` 引用的 ConfigMap/Secret 建索引）+
[`:157-169`](https://github.com/fluxcd/helm-controller/blob/v1.6.5/internal/controller/helmrelease_manager.go#L157-L169)
（`if opts.WatchConfigs { … WatchesMetadata(&corev1.ConfigMap{}, …, builder.WithPredicates(predicate.ResourceVersionChangedPredicate{}, …)) }`）。
`--watch-configs` 默认开：`main.go:380` `watchConfigs := !disableConfigWatchers`（feature gate 才关）。

**② 合并 + digest + 判定**

- 合并：[`internal/controller/helmrelease_controller.go:311-318`](https://github.com/fluxcd/helm-controller/blob/v1.6.5/internal/controller/helmrelease_controller.go#L311-L318) `values, err := chartutil.ChartValuesFromReferences(...)`
- 记 digest：同文件 `:400` `obj.Status.LastAttemptedConfigDigest = chartutil.DigestValues(digest.Canonical, values).String()`
- 判定：`internal/reconcile/state.go:137-146`（`VerifyRelease(...)` → `action.ErrConfigDigest` → `ReleaseStatusOutOfSync`）→
  `internal/reconcile/atomic_release.go:333`（`InSync` 直接 `return nil, nil`，**不**跑 upgrade）vs `:428-440`（`OutOfSync` → `NewUpgrade`）。
- 比对函数：[`internal/action/verify.go:166-181`](https://github.com/fluxcd/helm-controller/blob/v1.6.5/internal/action/verify.go#L166-L181)
  `if snapshot == nil || !chartutil.VerifyValues(digest.Digest(snapshot.ConfigDigest), vals) { return ErrConfigDigest }`。
- digest 的算法：[`chartutil/digest.go:24-34`](https://github.com/fluxcd/pkg/blob/chartutil/v1.27.2/chartutil/digest.go#L24-L34)（canonical JSON + `SortMapSlice`）。
- 官方文档（<https://fluxcd.io/flux/components/helm/helmreleases/>，Values 章节）：
  「**Changes to the combined values will trigger a new Helm release.**」

**注意（推论但直接由 digest 定义得出）**：digest 算的是**合并后的 values**，不是 ConfigMap 的字节。
ConfigMap 被 touch（`ResourceVersion` 变）会触发一次 reconcile，但只要合并结果不变就停在 `InSync`，
不会产生新的 Helm revision。

## 3.1 演练修正（2026-11-18，#290）：watch 是**按 label 过滤**的

上面①只读了 `if opts.WatchConfigs`，漏掉了传进 builder 的谓词。第二次读源码补齐：
`GetWatchConfigsPredicate(opts)` 把 `--watch-configs-label-selector` 编译成 label selector，而
[`fluxcd/pkg runtime/controller/watch.go`](https://github.com/fluxcd/pkg/blob/main/runtime/controller/watch.go)
里这个 flag 的**默认值不是空**，是 `meta.LabelKeyWatch + "=" + meta.LabelValueWatchEnabled` =
`reconcile.fluxcd.io/watch=Enabled`（`apis/meta/labels.go:20-25`）。没有这个 label 的 ConfigMap
根本不会入队，`valuesFrom` 引用的对象因此只能等 HelmRelease 自己的 `interval`（本例 30m）。

**现场证据（不是推论）**：mode ConfigMap 在 10:01:02 被写成 CPU 形态（`values.yaml` 变空），
helm-controller 从 09:54 那一次 upgrade 之后**再没有任何** jellyfin/immich 的 reconcile 日志；
Deployment 的 `nvidia.com/gpu: 1` 一直还在，新 pod 因此 Pending。给同一个对象补上
`reconcile.fluxcd.io/watch=Enabled` 后，20 秒内出现 `release in-sync with desired state`。

**结论的修正**："内容变化会触发 upgrade" 的前提是**那个对象带着 watch label**。`gpu-mode.py`
现在把它写进自己创建的 mode ConfigMap（`WATCH_LABELS`），并且把 label 缺失当作 drift 收敛 ——
否则这条接缝会静默退化成 30 分钟。

## `valuesFrom[].optional`：存在

- 类型别名：[`api/v2/helmrelease_types.go:171,213`](https://github.com/fluxcd/helm-controller/blob/v1.6.5/api/v2/helmrelease_types.go#L213)
  → `type ValuesReference = meta.ValuesReference`；字段本体在 fluxcd/pkg：
  [`apis/meta/reference_types.go:188-220`](https://github.com/fluxcd/pkg/blob/apis/meta/v1.30.2/apis/meta/reference_types.go#L188-L220)
  （历史副本 `api/v2beta1/reference_types.go:77-81` 同义）：
  「Optional marks this ValuesReference as optional. When set, a not found error for the values reference is ignored,
  but any ValuesKey, TargetPath or transient error will still result in a reconciliation failure.」
- **本集群 CRD 实测**（`kubectl get crd … | jq`）：`valuesFrom` item 的属性 = `kind, literal, name, optional, targetPath, valuesKey`，
  `required = [kind, name]` → `optional`、`literal` 都在当前 CRD 里。
- 语义（对方案很关键，因为 ConfigMap 是 CronJob 才创建的）：
  [`chartutil/values.go:181-201`](https://github.com/fluxcd/pkg/blob/chartutil/v1.27.2/chartutil/values.go#L181-L201)
  —— ConfigMap 不存在时，**不是** `optional: true` 就 `ErrResourceNotFound` 报 `ValuesError`；`optional: true` 时只记日志并跳过。
  官方文档同款描述：「optional … When true, a not found error for the values reference is ignored」。

## 合并语义

官方文档（同上）：「The values are merged in the order given, with the later values overwriting earlier,
and then **inline values overwriting those**. When `targetPath` is set, **it will overwrite everything before, including inline values**.」

源码：
[`chartutil/values.go:148-256`](https://github.com/fluxcd/pkg/blob/chartutil/v1.27.2/chartutil/values.go#L148-L256)
—— 依次 `MergeMaps(result, refValues)`，`targetPath` 分支在 `:233-247`（**替换该路径整棵子树**，`--set` 语法解析），
非 targetPath 分支在 `:249-253`，最后 `:255` `return MergeMaps(result, values)` 即 inline `spec.values` 最后合并且优先。
合并函数本体（深合并、右侧覆盖）：
[`chartutil/merge.go:19-40`](https://github.com/fluxcd/pkg/blob/chartutil/v1.27.2/chartutil/merge.go#L19-L40)。

## 「无法用合并删除一个已有 key」——**部分错误，需要分清**

- 事实 A：**只「不写」某个 key 删不掉它**（保留前序来源/ chart 默认值）。实测见附录 C 第三组。
- 事实 B：**写 `null` 可以删掉它**——Helm 的 coalesce 会丢掉值为 `null` 的 key。实测（helm v4.3.2，
  helm-controller v1.6.5 依赖 helm v4.2.4，见 `go.mod:44`）：`resources.limits.nvidia.com/gpu: null` → 渲染结果里该 key 消失。
- 事实 C（对方案最要命）：**在同一份合并里，先出现的来源删不掉后出现的来源设置的 key**。
  因为 `spec.values` 是最后合并、优先级最高的那个（`values.go:255`），
  所以**用 `valuesFrom` 里的 `nvidia.com/gpu: null` 删不掉 `spec.values` 里写的 `nvidia.com/gpu: 1`**
  （`apps/immich/helmrelease.yaml:162`、`apps/jellyfin/helmrelease.yaml:70`）。
- 唯一能压过 inline values 的是 `targetPath`（`:233-247`，文档原话 "overwrite everything before, including inline values"），
  但它是**整棵子树替换**：想用 `targetPath: controllers.machine-learning.containers.app.resources.limits`
  就必须在 ConfigMap 里重新写全 `memory: 4Gi`，否则连内存 limit 一起被抹掉。

---

# 4. 驱动 probe 失败 / GPU 掉总线后，allocatable 变 0 还是保持旧值？pod 会被驱逐吗？

## 结论

- **`node.status.allocatable['nvidia.com/gpu']` → 0**（kubelet 只把 *healthy* 设备计入 allocatable）。
- **`node.status.capacity['nvidia.com/gpu']` 保持旧值（4）一段时间**：设备被标记 unhealthy 时仍计入 capacity；
  端点彻底消失后有 **5 分钟** `endpointStopGracePeriod`，之后 capacity 置 0、allocatable 的 key 被删。
- **已经在跑的 GPU pod 不会被驱逐、也不会被重启**。kubelet 没有这条驱逐路径；device 不健康只会（可选地）写 pod 状态。
- 时间窗：kubelet 处理到事件后，最迟一个 **node status 同步周期（默认 10 s）** 就体现在 node 对象上；
  但如果要等 device plugin 自己崩掉再重启，则要加上崩溃/重启（backoff）的时间 —— 这条链路下**可能几分钟**，
  而且有一个「永远不会变 0」的例外场景，见 §4.5。

## 出处与引文（kubelet v1.35.10，即本集群 `v1.35.10`）

[`pkg/kubelet/cm/devicemanager/manager.go:444-496`](https://github.com/kubernetes/kubernetes/blob/v1.35.10/pkg/kubelet/cm/devicemanager/manager.go#L444-L496)：

```go
for resourceName, devices := range m.healthyDevices {
    ... failure/absent endpoint -> deletedResources
    else {
        capacity[v1.ResourceName(resourceName)]    = *resource.NewQuantity(int64(devices.Len()), resource.DecimalSI)
        allocatable[v1.ResourceName(resourceName)] = *resource.NewQuantity(int64(devices.Len()), resource.DecimalSI)
    }
}
for resourceName, devices := range m.unhealthyDevices {
    ...
    else {  // 仍在 grace 内、端点还在
        capacityCount := capacity[resourceName]
        capacityCount.Add(*resource.NewQuantity(int64(devices.Len()), resource.DecimalSI))
        capacity[resourceName] = capacityCount      // 只加 capacity，不加 allocatable
    }
}
```

→ **unhealthy 设备计入 capacity、不计入 allocatable**，这就是「capacity 还是 4、allocatable 已经是 0」的由来。

- 端点断开即「全标 unhealthy」：
  [`manager.go:245-257`](https://github.com/kubernetes/kubernetes/blob/v1.35.10/pkg/kubelet/cm/devicemanager/manager.go#L245-L257)
  `PluginDisconnected` → `m.markResourceUnhealthy(logger, resourceName)`，
  后者清空 `healthyDevices`（`manager.go:419-430`）。
- 什么会让端点断开：`ListAndWatch` 流报错即客户端 `Run` 返回 → handler 断开连接 → 上面那条：
  [`plugin/v1beta1/client.go:81-99`](https://github.com/kubernetes/kubernetes/blob/v1.35.10/pkg/kubelet/cm/devicemanager/plugin/v1beta1/client.go#L81-L99) +
  [`plugin/v1beta1/handler.go:122-134`](https://github.com/kubernetes/kubernetes/blob/v1.35.10/pkg/kubelet/cm/devicemanager/plugin/v1beta1/handler.go#L122-L134)。
  注意 kubelet **不会自己重连**：只有设备插件重新创建 socket（新进程）才会再注册。
- 5 分钟 grace 常数：
  [`types.go:118-122`](https://github.com/kubernetes/kubernetes/blob/v1.35.10/pkg/kubelet/cm/devicemanager/types.go#L118-L122)
  `const endpointStopGracePeriod = time.Duration(5) * time.Minute`，判定在 `endpoint.go:73-77`。
- 写进 node 对象：`container_manager_linux.go:968-970`（→ deviceManager.GetCapacity）+
  [`pkg/kubelet/nodestatus/setters.go:265-323`](https://github.com/kubernetes/kubernetes/blob/v1.35.10/pkg/kubelet/nodestatus/setters.go#L265-L323)：
  `node.Status.Capacity[k] = v` / `node.Status.Allocatable[k] = v`；
  被移除的资源 capacity 显式置 0（`:273-284`）、allocatable 里对应 key 被 `delete`（`:297-304`）——
  所以资源彻底消失后 `kubectl get node -o jsonpath '{.status.allocatable.nvidia\.com/gpu}'` 会是**空**而不是 `0`，两者对调度等价。
- 同步节奏：kubelet 默认 `NodeStatusUpdateFrequency = 10s`、`NodeStatusReportFrequency = 5m`，
  [`pkg/kubelet/apis/config/v1beta1/defaults.go:137-149`](https://github.com/kubernetes/kubernetes/blob/v1.35.10/pkg/kubelet/apis/config/v1beta1/defaults.go#L137-L149)。

## 不会被驱逐

- devicemanager 里搜不到任何 eviction 代码（`grep -i evict pkg/kubelet/cm/devicemanager/*.go` → 0 命中）。
- 设备健康变化唯一会写 pod 的地方是 `pod.Status` 里的 allocated-resources 状态
  （`manager.go:1130 UpdateAllocatedResourcesStatus`，受 `ResourceHealthStatus` feature gate 控制），与驱逐无关。

## 4.5 设备插件侧（本集群实测版本）

本集群 `kubectl -n gpu-operator get ds nvidia-device-plugin-daemonset`：
镜像 `nvcr.io/nvidia/k8s-device-plugin:v0.20.1`，env `FAIL_ON_INIT_ERROR=true`、`MIG_STRATEGY=single`、
`CDI_ENABLED=true`；time-slicing 配置来自 `cm/time-slicing-config` 的 `ts-replicas-4`
（`replicas: 4`，`resources: [name: nvidia.com/gpu]`）。gpu-operator `v26.7.2`。

- **设备被标记 unhealthy（典型：XID 事件 / 拿不到 device handle）**：
  [`internal/rm/health.go:78-170`](https://github.com/NVIDIA/k8s-device-plugin/blob/v0.20.1/internal/rm/health.go#L78-L170)
  （`unhealthy <- d`）→
  [`internal/plugin/server.go:266-285`](https://github.com/NVIDIA/k8s-device-plugin/blob/v0.20.1/internal/plugin/server.go#L266-L285)
  `d.Health = pluginapi.Unhealthy; s.Send(ListAndWatchResponse{...})`（注释还写着 `FIXME: there is no way to recover from the Unhealthy state.`）
  → kubelet 得到 unhealthy 列表 → allocatable 0、capacity 4。
- **插件启动时 NVML init 失败**（掉总线后的重启路径）：
  [`internal/plugin/factory.go:96-108`](https://github.com/NVIDIA/k8s-device-plugin/blob/v0.20.1/internal/plugin/factory.go#L96-L108)
  `if o.failOnInitError { return nil, fmt.Errorf("nvml init failed: %v", ret) }` →
  [`cmd/nvidia-device-plugin/main.go:196-200`](https://github.com/NVIDIA/k8s-device-plugin/blob/v0.20.1/cmd/nvidia-device-plugin/main.go#L196-L200)
  `os.Exit(1)` → pod 起不来 / crashloop → 不注册 → 该节点**从来没有** `nvidia.com/gpu`（allocatable 为空）。
  这就是「GPU 掉总线后 `docs/gpu.md` 里 4→0 且两个 app 变 Pending」的机制。
- ⚠ **例外（影响降级判据）**：健康检查**跑起来之后**若要重新 NVML init 失败，插件不会退出，只打一行
  「Failed to start health check: …; **continuing with health checks disabled**」
  （[`internal/plugin/server.go:151-157`](https://github.com/NVIDIA/k8s-device-plugin/blob/v0.20.1/internal/plugin/server.go#L151-L157)），
  并且 v0.20.1 的健康检查只监听 XID 事件、**不重新枚举设备数** —— 即「插件进程还活着 + 设备悄悄消失」这一支上，
  kubelet 会**继续认为有 4 个健康设备**。见「仍不确定」第 2 条。

---

# 仍不确定（查不到 / 未验证）

1. **immich 真镜像是「同一份 libcublas/cudnn」的复现，不是我直接跑 `release-cuda` 镜像**
   （本机没跑容器）。两条可能路径（provider 库加载失败 → 跳过；或加载成功但 `cudaSetDevice` 抛错 → fallback）**都落到 CPU**，
   所以结论稳；但「首请求日志里到底出现哪一条 WARNING」没有实证。置信度：结论高，日志文本中。
2. **「GPU 掉总线、插件进程仍活着且健康检查已降级」时 allocatable 会不会保持 4 —— 查不到一手实证。**
   源码支持「保持旧值」（§4.5 例外），而 `docs/gpu.md` 记录的现场是「变 0」（那是启动期 probe 失败的路径）。
   两者不矛盾但**判据的时间窗不确定**：最坏情况下列「所有节点 allocatable == 0」可能长时间不成立。
   验证成本低：在 cp-1 上手动 `kubectl -n gpu-operator delete pod <device-plugin>`（会走 §4.5 的启动失败路径）
   vs 造 XID（走 unhealthy 路径），两者对 allocatable 的时序不同 —— 未做。
3. **`valuesFrom` 变化触发的 upgrade 是否一定产生新 ReplicaSet/滚动**：值变化会改 Deployment 模板（如 limits、env），
   但「只改 Helm 注释类值」时 pod 未必重启。未逐案验证。
4. **1080p H.264→H.264 在 cp-x 上的真实速度**：查不到本集群实测；§2 的数字是另一台 4 vCPU 机器的 ffmpeg 代理测量
   （合成源、无字幕 burn-in、无 tone-mapping）。4K / HDR / 字幕烧录的余量未测。
5. **jellyfin fork 与上游的差异**：只核对了 fork 的自我描述（`apps/jellyfin/helmrelease.yaml:2-6`）为
   「built FROM the OFFICIAL jellyfin/jellyfin」；没有 diff 过 `ghcr.io/jpvenson/jellyfin.pgsql` 的实际二进制/层。
6. **Helm `null` 删除 key 的行为**是用 helm v4.3.2 CLI 验证的，而 helm-controller v1.6.5 依赖 helm v4.2.4
   （`go.mod:44`）；两者的 coalesce 语义未见变更说明，但**不是同一版本**。

---

# 附录（可复现的命令）

## A. 由 digest 反查 immich 版本

```bash
TOK=$(curl -sS "https://ghcr.io/token?scope=repository:immich-app/immich-machine-learning:pull&service=ghcr.io" | jq -r .token)
curl -sS -H "Authorization: Bearer $TOK" \
  -H "Accept: application/vnd.oci.image.index.v1+json" \
  "https://ghcr.io/v2/immich-app/immich-machine-learning/manifests/sha256:2ae48a3234d153a4c8a90abc490e069fa16f8d8da7e16aee5339b96f3ad750d4" | jq .annotations
# -> org.opencontainers.image.version: v3.2.0
#    org.opencontainers.image.revision: 1b6098c9dbfffe978bec2d414606ed7a4c8e019a
```

## B. ORT 无设备 fallback 复现（本次实测）

```bash
uv venv -p 3.13 venv && VIRTUAL_ENV=$PWD/venv uv pip install \
  "onnxruntime-gpu==1.26.0" onnx numpy "nvidia-cublas-cu12==12.2.5.6" "nvidia-cufft-cu12==11.0.8.103" \
  "nvidia-curand-cu12==10.3.3.141" "nvidia-cuda-nvrtc-cu12==12.2.140" \
  "nvidia-cuda-runtime-cu12==12.2.140" "nvidia-cudnn-cu12==9.10.2.21"
# 一个只有 Add 的 tiny onnx 模型，然后：
LD_LIBRARY_PATH=$(ls -d venv/lib/python3.13/site-packages/nvidia/*/lib | tr '\n' ':') venv/bin/python ort_probe.py
# 关键输出：EP Error ... line=336 ... expr=cudaSetDevice(info_.device_id)
#           Falling back to ['CPUExecutionProvider'] and retrying.
#           session OK; active providers: ['CPUExecutionProvider']
```

## C. Helm 合并/`null` 语义（本次实测，helm v4.3.2）

```text
chart/values.yaml: resources.limits = {memory: 4Gi, nvidia.com/gpu: 1}
-f 覆盖 {resources: {limits: {nvidia.com/gpu: null}}}  -> limits: {"memory":"4Gi"}          # null 删掉 key
-f 覆盖 {resources: {limits: {memory: 4Gi}}}           -> {"memory":"4Gi","nvidia.com/gpu":1} # 不写 = 保留
```

## D. 本集群只读查询（本次用到的）

```bash
kubectl -n flux-system get deploy helm-controller -o jsonpath='{.spec.template.spec.containers[0].image}'
kubectl get crd helmreleases.helm.toolkit.fluxcd.io -o json | jq -r \
  '.spec.versions[0].schema.openAPIV3Schema.properties.spec.properties.valuesFrom.items.properties|keys'
kubectl -n gpu-operator get ds nvidia-device-plugin-daemonset -o jsonpath='{...image}{...env}'
kubectl -n gpu-operator get cm time-slicing-config -o jsonpath='{.data}'
```
