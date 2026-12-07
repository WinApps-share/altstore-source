# WinApps 应用源

原订阅入口：[apps.json](https://raw.githubusercontent.com/WinApps-share/altstore-source/main/apps.json)。目标客户端为 AltStore Classic 和 SideStore，不用于 PAL。每个应用在 `apps/` 下有一份独立 JSON；源名称、标识和图标在 `scripts/source.py`，不需要 `source.json`。

## 手动新增或更新

复制 [应用模板](templates/app.json) 到 `apps/应用名.json`，再替换示例数据。生成和查更脚本只读取 `apps/*.json`，不会扫描 `templates/`。

- 基本资料填写名称、Bundle ID、开发者、详情和图标。副标题、颜色、分类和截图可按需删除。
- `versions` 第一条是当前版本。版本号、Build 和最低 iOS 以 IPA 内的 Info.plist 为准；日期用 ISO 8601，大小按字节。需要保留对旧 iOS 的兼容时，保留旧版本记录。不要在 App 对象上重复填写兼容字段。
- `update` 是可选的。启用时填写该 App 的官方 GitHub 地址和 IPA 文件名正则；只想手动更新就删掉整个 `update` 段。

生成后的 `apps.json` 与清单一起提交：

```sh
python3 scripts/source.py build
python3 scripts/source.py build --check
python3 -m unittest discover -s tests -v
```

## 自动查更（逐个 App 自愿启用）

查更写入时按版本号管理历史：版本号相同只更新当前条目（包括 Build 变化）；真正的新版本号才新增记录。不会自动降级。

对于获准分发、使用 GitHub Releases 发布 IPA 的应用，可在清单里加一段：

```json
"update": {
  "type": "github-release",
  "url": "https://github.com/example/example-app",
  "regex": "Example-[0-9]+[.][0-9]+[.]ipa"
}
```

默认跳过草稿和预发布，不拼接下载地址。脚本只下载到临时目录并读包内元数据，不解包安装或运行；验证大小、上游提供的 SHA-256、Bundle ID 和版本。失败时保留旧清单。没有匹配的 IPA 时不变更；上游如果就地覆盖旧安装包，请人工核对，不自动替换历史链接。

`url` 填 GitHub 仓库首页或 Releases 列表的完整 HTTPS 地址。当前查更只支持 GitHub Releases。

`regex` 对整个文件名匹配，不区分大小写，只接受 `.ipa`，且必须唯一匹配。上例可以匹配 `Example-1.2.ipa`，不匹配 `Example-1.2-beta.ipa`；固定文件名可写 `Example[.]ipa`。

```sh
python3 scripts/source.py update demo --dry-run # 只查 apps/demo.json，不写文件
python3 scripts/source.py update demo --force   # 同版本也校验并写回 App 清单与总订阅
python3 scripts/source.py update demo --force --preview # 输出到独立测试目录，不覆盖
python3 scripts/source.py update demo           # 只更新这一份及生成的总源
python3 scripts/source.py update                # 检查全部已启用的清单
```

终端会实时显示查版本、单行下载进度条、校验和生成阶段；Actions 和重定向日志保留普通文本。每次连接/等待网络数据最多 25 秒，每个应用默认总计 300 秒。可用 `--timeout 180` 指定总时限（1–3600 秒，macOS/Linux）；超时保留原清单并在 Summary 列出最后步骤。

查更会优先使用环境变量 `GH_TOKEN` 或 `GITHUB_TOKEN`。本地没有这两个变量时，使用已登录的 GitHub CLI；Actions 使用工作流自带 Token。没有认证仍可查公开仓库，但 API 额度较低。Token 不写入清单或日志。

GitHub Actions 每天北京时间 08:23 检查，也可以手动指定 App 或勾选 force 测试（生成测试文件，可从 Actions 下载，不覆盖正式清单）。Summary 列出各项结果；有可用更新时，工作流先校验生成结果，再将清单和 `apps.json` 一起提交到 `main`，不开 PR。如果 `main` 同时被其他提交更新，普通推送会被拒绝，不会强推覆盖；下轮从最新版本重新检查。如果仓库规则禁止 Actions 直推，工作流会报错，不会绕过规则。未填写 `update` 的应用仍是手动维护。
