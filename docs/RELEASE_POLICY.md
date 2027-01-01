# Batch release policy / 集中发版规则

Pull requests and pushes to main are for integration and validation. They **do not**
automatically change the application version, create a version tag or publish a
GitHub release. Accumulate reviewed improvements and select a version deliberately.

## Release checklist

1. Decide the next unused version. Change `video_automation/__init__.py` once
   in the release batch; merge only reviewed changes.
2. Require the complete native and pure-Python test matrix on Windows and Linux,
   and the independent Windows Standard package/upgrade verification to pass for
   the exact release commit. Check the official installer, ZIP and SHA256 manifest.
3. Only after the exact main commit has passed the required gates, manually run
   **Build desktop release** from main with the explicit matching version tag.
   The default `publish: false` validates without making a release. Set
   `publish: true` only for the approved release batch. A tag push alone does
   not publish a release.
4. The publishing workflow verifies the current main commit and its CI artifact,
   creates the explicit unused tag if needed, refuses an existing release or a
   tag pointing to another commit, and publishes only after verifying the staged
   draft's asset names, SHA-256 digests and sizes.
5. Verify GitHub's published release and the download files. Update the separate
   website's English and Chinese download metadata only after publication succeeds.

Do not move an existing version tag, overwrite released assets, or publish from
an unverified PR artifact. If any test, artifact check or release verification fails,
stop and investigate; do not bypass the gate. Keep historical releases intact.

## 中文

PR 合并和 main 推送只运行测试、构建及验收，不自动改版本号、不自动打 tag、
不自动发布。改动积累到一个完整发布批次后，由维护者手动选择唯一新版本。
完整 Windows/Linux 原生与回退测试、Windows 安装包验收和 SHA-256 检查通过，
再从准确的 main 提交手动运行发布工作流，输入唯一版本 tag，默认仅校验；
正式发布需显式开启 publish，由工作流验证后创建对应 tag。官网中英下载信息
在 GitHub 正式发布且资产核验成功之后再更新。任何验证失败均停止，不覆盖历史版本。
