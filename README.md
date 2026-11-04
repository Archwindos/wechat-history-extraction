# 微信聊天记录导出与本地备份

面向 Windows 微信 4.x 的本地微信聊天记录导出与备份工具，支持好友聊天、群聊导出 TXT、PDF，提取合并转发的聊天记录，并筛选时间、发言人和最近消息数量。当前仅在部分 Windows 微信 4.x 环境验证；微信更新、数据库格式变化或本地缓存清理可能影响使用。

本仓库提供源码。源码目录不附带可执行程序、微信数据、密钥或导出结果。

## 便携版：解压即用

适用于 Windows 10/11 x64。将完整离线 ZIP 解压到一个可写文件夹，双击 `微信聊天导出.exe`。程序已包含必要的 Python 运行时、首次连接组件、媒体解码器、精简 XeLaTeX 和中文字体；使用者无需安装 Python、conda、Pandoc 或 MiKTeX。请保留旁边的 `_internal`、`runtime` 和 `licenses` 文件夹，不要只复制 EXE。

在 [GitHub Releases](https://github.com/Archwindos/wechat-history-extraction/releases) 下载 `wechat-history-extraction-v4.2.0-windows-x64-offline.zip`，这是包含 TXT、PDF 和首次连接功能的完整离线版。普通使用请选择 Windows 离线包；源码压缩包用于开发，不附带运行组件。旧版的外部依赖要求可能不同。

### 首次连接

1. 登录电脑版微信，在微信“设置 → 账号与存储”查看数据保存位置。
2. 打开导出程序，点击“连接微信…”。选择包含账号文件夹的 `xwechat_files` 目录，再选择本机账号。
3. 点击“连接 / 提取本机密钥”。首次提取会关闭微信，请从桌面重新打开微信并自行完成登录，保持导出程序运行，等待连接完成。
4. 以后会复用本机有效密钥；更换账号或密钥失效时，在连接窗口勾选“重新提取本机密钥”。

程序只读取本机数据，不会自动替你完成微信登录。密钥、设置和数据库快照保存在程序旁的 `private-data` 中。给朋友分享时发送干净的便携 ZIP，让对方在自己的电脑首次连接；不要复制自己已经使用过的整个文件夹。

![首次连接本机微信，合成演示](docs/images/first-connection.png)

## 源码运行

开发者可使用 64 位 Python 3.11 或更新版本，在仓库根目录运行：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python app.py
```

源码运行时，PDF 需要含 XeLaTeX 的 TeX 发行版，例如 [MiKTeX](https://miktex.org/download)，不再需要 Pandoc。可把 `xelatex` 加入 PATH，或设置 `WECHAT_XELATEX` 为其完整路径；没有随包字体时使用系统微软雅黑或宋体。`WECHAT_DATA_ROOT` 可指定微信数据目录。

命令行连接入口仍保留：`python tools/setup_local.py --data-root "<xwechat_files 目录>"`，多账号可加 `--account "<账号目录名>"`。源码与便携程序分别使用各自目录下的 `private-data`。

## 运行与导出

1. 完成首次连接后，在主窗口选择聊天。
2. 填写完整群名或好友备注，确认要导出的聊天。
3. 在主窗口选择“最近 N 条”或“全部本地记录”、导出内容和 TXT / PDF 格式。
4. 需要筛选时，点击“设置…”调整时间、发言人及是否保留时间戳、发言人和标题；点击“完成”返回主窗口。
5. 点击导出并选择保存位置。完成后，可直接点“打开文件”或“转发目录”查看结果。

时间范围包含起止分钟；“最近 N 条”在时间和发言人筛选后生效。“全部本地记录”导出符合筛选条件的全部记录。主窗口会显示当前筛选和显示设置的摘要，导出过程中会显示进度并锁定输入，避免中途更改条件。

在“设置…”中可勾选“关闭窗口后转到后台”，默认不勾选。未勾选时，点击右上角“×”正常退出；勾选后收进 Windows 系统托盘，正在进行的导出会继续，当前输入和筛选设置会保留。此选择会自动保存，下次启动继续生效。图标可能位于右下角的“∧”隐藏图标区域；双击图标、右键选择“打开”，或再次启动同一位置的程序，都能恢复原窗口。右键托盘图标选择“退出”可结束程序；导出进行中需等待任务完成后退出。

![微信聊天记录导出主窗口](docs/images/main-portable.png)

![按时间与发言人筛选的导出选项](docs/images/export-options.png)

截图展示真实程序的合成演示界面，不含个人聊天。空状态界面用于说明操作位置，不代表已经连接到聊天数据或完成导出。

导出文件及校验清单默认保存到 `exports`，本机设置、密钥和数据快照保存在 `private-data`。已有有效密钥时可以继续使用；密钥失效时需重新运行首次连接步骤。

PDF 直接使用 XeLaTeX，包含本机图片、表情的静态画面，以及可找到的视频预览图。文件封面优先使用本地缩略图；缺失时可尝试生成 PDF 文件首页。Word、PowerPoint、Excel 文件首页需要本机安装对应的 Microsoft Office 程序。

导出过程只使用本机已经保存的聊天和媒体，不联网下载缺失媒体。缓存已清理、文件缺失、格式不支持或无法读取时会保留占位；占位不表示该消息原本没有附件。普通文字导出不需要下载语音转写模型。

## 合并转发聊天记录

“合并转发”指微信中点开后可以阅读多条消息的聊天记录卡片。

- **正常聊天**：主文件标明“合并转发”，只保留卡片标题、最多三行预览及详情文件位置。完整内容自动另存，不会把长篇转发混入日常聊天正文。
- **仅合并转发**：在所选聊天范围中查找转发，主文件作为转发索引。适合单独整理别人发来的聊天记录。
- **多层转发**：转发内还有转发时，也会各自生成详情文件，通过相对文件名关联。选择 PDF 时，索引和详情均为 PDF；选择 TXT 时，均为 TXT。

例如选择保存为 `读书会.txt`，会得到：

```text
读书会.txt                          # 主聊天或转发索引
读书会.txt.manifest.json            # 数量、完整性状态和文件校验值
读书会.txt_转发记录/
    0001_讨论记录.txt               # 第一份转发的完整内容
    0002_参考讨论.txt               # 嵌套的另一份转发
```

请将主文件与转发目录一起保留。为避免覆盖已有资料，重导时请选择新文件名。

筛选时间、发言人以及“最近 N 条”均针对**外层聊天消息**；命中一张转发卡片后，其内部消息完整保存，不再次按外层时间或发言人裁掉。“最近 20 条”表示从最近 20 条聊天中寻找转发，并非最近 20 份转发。时间戳、发言人等显示选项同时应用于详情文件。

只提取消息中已存于本机的内嵌明细。记录损坏、缺少明细或嵌套过深时会明确标注，不把卡片预览当作完整内容。可先在微信中打开该转发，再重新导出。PDF 会尝试按内层消息的媒体标识寻找本地图片、表情、视频预览和文件封面；找不到时保留占位。

## 开发与构建

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest tests
python tools/build_portable.py --tex-dir "<精简 TeX 目录>" --fonts-dir "<字体目录>"
```

`WeChatExport.spec` 只收集必要运行依赖，使用目录式打包，避免每次启动解压全部组件。`tools/build_portable.py` 默认输出至 `output/portable-build/core/WeChatExport`，并生成体积、文件哈希和依赖来源清单。`tools/prepare_tex_runtime.py` 从构建机已有的 MiKTeX 提取排版依赖，完成隔离及搬迁验证；它需要本机 MiKTeX 和已生成的 XeLaTeX 格式文件。构建者须传入实际路径，并准备随包许可材料。

便携程序支持 `--self-check "<新的输出目录>"`，只用合成数据检查运行依赖、窗口、图片解码、引用、合并转发及 TXT/PDF。它不连接真实微信或提取密钥。测试通过不代表所有微信版本、账号数据、媒体格式或另一台电脑上的首次连接均已验证。

分发者须检查实际随包依赖的许可证、署名和相应源码交付要求，具体见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

如提供 Release，应从整理后的源码重新构建，仅打包程序、使用说明和完整第三方许可文件，并按适用许可提供相应源码及构建资料。不要复制已有的本机使用目录，或将 `private-data`、`exports`、缓存、日志与测试数据放入 Release。

## 来源与许可

`vendor/wechat-decrypt` 包含 [tzwkb/wechat-decrypt](https://github.com/tzwkb/wechat-decrypt) 的最小运行时源码，基于 commit `f0b3f9f95dda2d954ee3dbe1d139fb1944a5ecfd`，含本项目的本地适配修改。上游 MIT 许可证保存在该目录的 `LICENSE`。

媒体格式处理参考 [weflow-cli](https://github.com/zhuobichen/weflow-cli/tree/5ad2fca0c9156224a1a69e4c13b9f81752b6459b) 的固定版本。完整第三方声明及 PyMuPDF、FFmpeg 的分发条件见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

本项目采用 [GNU Affero General Public License 第 3 版](LICENSE)（`AGPL-3.0-only`），允许商业使用、修改和再分发，须遵守其开源及相应源码交付等义务。第三方代码继续适用各自许可证，vendored 上游 MIT 声明完整保留。PyMuPDF、MuPDF 及其他随包依赖的具体来源和分发要求见第三方声明。

