# 百度离线下载队列封装设计（2026-11-28）

## 背景

`chrome_upload.py` 已实现百度离线下载 + ETag 版本目录隔离，跑通验证。
后续会持续增加下载任务（chrome 插件 x 等），需要把通用能力抽出来，
让新增任务变成"往清单里加一条配置"。

## 架构

```
baidu_offline.py    通用库（无业务知识）
  ├─ 鉴权：BDUSS/STOKEN/CVSRF Cookie 拼装、GET/POST form
  ├─ 版本探测：HEAD ETag → version_dir({remote_dir}/{etag}/)
  ├─ 网盘：xpan_list（兼容 name / server_filename）
  ├─ 下单：cloud_dl_add（source_url → save_path=版本目录）
  ├─ 轮询：cloud_dl_wait（list_task）
  └─ sync_job(job, force, dry) → 单作业完整流程 + 结果 dict

download_queue.py   队列任务（runner.py 注册）
  ├─ JOBS：清单（新增下载任务只加一条 dict）
  ├─ 周日调度门禁（--force / --only 可绕过）
  └─ 遍历 JOBS 逐个 sync_job，单作业失败不阻断其他

chrome_upload.py    薄兼容层（转调 download_queue.run）
runner.py           注册名改为 download_queue，保留 chrome_upload 别名
```

## 作业配置格式

```python
{
    "key": "chrome_win64",              # 唯一标识
    "name": "Chrome Win64 MSI",         # 显示名
    "url": "https://dl.google.com/...", # 源 URL（HEAD 取 ETag + 下单）
    "filename": "googlechrome...msi",   # 落盘文件名（预检用）
    "remote_dir": "/apps/文件上传/chrome/win64",  # 网盘子目录
}
```

新增任务只需加一条 dict，零业务逻辑代码。

## 单作业流程（sync_job）

1. `HEAD` 取 ETag，剥引号；失败 → 返回 `error`，不阻断队列
2. 算版本目录 `{remote_dir}/{etag}/`
3. `xpan_list(版本目录)` 查 `filename` 是否存在 → 存在则 `up_to_date` 跳过
4. 缺失 → `cloud_dl_add(url, 版本目录)` → 轮询 `list_task` 至完成
5. 返回 dict：`{ok, status, key, name, version_dir, task_id, message}`

`force=True` 跳过预检强制重拉（仍进版本目录，不撞名）；
`dry=True` 只返回版本目录，不 HEAD、不下单。

> 2026-12-01 修正：`force` 不再由队列透传给 `sync_job`。`force` 只绕过调度窗口，
> 同名去重预检始终保留（手动触发不能跳过去重）。确需覆盖已存在文件时才用
> 独立的 `redownload` → `sync_job(job, force=redownload, ...)`。

## 调度与结果契约

- 周日统一跑全部 JOBS（`weekday()==6`），非周日返回 `skipped`
- `--force`：只绕过周日门禁（同名去重仍保留）；强制重拉全部用 `--redownload`
- `--only download_queue`（或旧名 `chrome_upload`）：单独跑
- 返回 JSON：`{ok, status, message, stages: {download: [单作业结果...]}}`
  顶层 `status`：`ok` / `error` / `up_to_date` / `skipped`

## 验证顺序

1. **本地**：`python download_queue.py --dry-run`（零凭据）
2. **本地**：直接调 `sync_job` 对现有 chrome 作业做只读预检（用本机 BDUSS）
3. **GitHub**：以上通过后推送，触发 `only=download_queue` 真实跑一次

## 关键不变量

- 版本目录隔离：不同 ETag 落不同目录，永不产生 `(1)` 副本
- 不做删除/重命名：`filemanager delete` 从 Actions IP 调会触发百度风控
- 失败降级：HEAD/list/下单异常 → 该作业 error，其他作业继续
- 逐平台增量：只拉缺失的作业，已同步的秒过
