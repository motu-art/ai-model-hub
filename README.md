# AI Model Hub

轻量级 NAS 模型下载与版本管理 Web 应用，支持 Hugging Face Hub 和 ModelScope。

## 功能
- 粘贴模型仓库 URL，自动识别平台、仓库 ID 和默认 revision
- 支持手动指定 revision
- 后台任务队列；浏览器关闭不影响下载
- 下载失败可重试；重启后排队任务自动恢复
- 以 `平台/组织/模型/版本` 组织文件
- SQLite 保存任务、版本、标签、文件数和总大小
- 同一仓库的不同 revision 分开保存

## 群晖部署
1. 在 NAS 创建共享文件夹 `AI-Models`。
2. 将本项目放到例如 `/volume1/docker/ai-model-hub`。
3. 检查 `compose.yaml` 中 `/volume1/AI-Models` 路径是否正确。
4. DSM Container Manager -> 项目 -> 新增，选择项目目录并构建启动。
5. 浏览器访问 `http://NAS_IP:8080`。

也可以 SSH 到项目目录运行：
```bash
docker compose up -d --build
docker compose logs -f
```

## 支持的 URL 示例
- `https://huggingface.co/Qwen/Qwen2.5-7B-Instruct`
- `https://huggingface.co/org/model/tree/main`
- `https://modelscope.cn/models/Qwen/Qwen2.5-7B-Instruct`
- `https://modelscope.cn/models/org/model/tree/master`

默认 revision：Hugging Face `main`，ModelScope `master`。如需下载特定分支/标签/提交，可在 Revision 输入框填写。revision 会作为独立目录保存。

## 目录结构
```text
AI-Models/
  huggingface/
    Qwen/
      Qwen2.5-7B-Instruct/
        main/
  modelscope/
    Qwen/
      Qwen2.5-7B-Instruct/
        master/
```

数据库位于项目目录 `data/hub.sqlite3`，模型文件位于 NAS 共享目录。删除容器不会删除模型或数据库；删除项目目录会删除数据库，请先备份 `data/`。

## 断点续传说明
下载由 huggingface_hub / modelscope SDK 负责文件级缓存与续传。任务失败后点击“重试”，或容器重启后重新排队，会复用已完成/可复用的缓存文件。具体单文件续传能力受各平台 SDK、服务器 Range 支持及网络状态影响，不承诺所有源都能从任意字节位置续传。

## 认证与网络
- 公开模型通常无需 Token。
- 私有或受限模型可在 compose 环境变量中设置 `HF_TOKEN` / `MODELSCOPE_TOKEN`。
- 国内网络访问 HF 可设置 `HF_ENDPOINT=https://hf-mirror.com`；镜像可用性与同步情况由镜像服务决定。
- 建议只在可信局域网访问。当前示例没有内置登录、HTTPS 或公网访问防护，不要直接暴露到公网。

## 当前版本边界
这是可运行的 MVP：支持下载、任务列表、重试、版本目录和标签记录。标签可在提交时设置；模型库标签的网页内编辑、暂停/取消任务、实时百分比进度、模型删除/移动、自动识别模型卡片元数据、下载限速和多用户权限可在下一版增加。
