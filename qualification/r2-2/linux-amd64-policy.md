# R2.2 自用 Linux AMD64 资格策略

此策略仅适用于 404404/keystone 的 feature/r2.2-preview-ocr 分支。
应用冻结基线为 08a469246a66a0482d13f4a751919c4a887d8e40。
本次策略变更会产生新的候选 SHA，所有资格必须在新 SHA 上重新取得。

## 必需资格

Linux AMD64 上的 Python 3.12 / 3.13、Ruff、完整应用回归、
真实 FFmpeg 媒体及 RTSP 生命周期测试、Dashboard 类型检查、
Lint、测试与构建、Compose、Home Assistant AMD64、Baseline、
AMD64 应用及 PostgreSQL Docker 构建、AIO 实际镜像资格。
Preview Publisher 还需校验来源工作流、仓库、分支祖先、精确 SHA、
成功作业及 Baseline 证据。发布时验证镜像架构、OCI revision、
固定 digest 和已有供应链检查。

## 不适用

此分支的 Linux ARM64、macOS、Homebrew、Windows、CUDA 为 NOT_REQUIRED。
Intel GPU 硬件资格留待目标主机验证。应用的平台兼容代码继续保留。

R2.1 和正式跨平台 CI、Homebrew、Release 保持原有要求。
main、上游贡献分支和其他分支不继承本策略。后续 develop 或 feature
分支须经过明确的分支授权、工作流触发与 Publisher 白名单审查后单独启用。
资格通过不会自动发布镜像或部署。历史失败记录保留。
