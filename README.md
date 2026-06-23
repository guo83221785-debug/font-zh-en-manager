# Light Font Manager

这是一个 Windows 本地字体管理小工具，用来解决“设计软件显示中文字体名，但字体文件夹里只看到 FZHT.ttf 这类文件名”的问题。

## 功能

- 添加多个自选字体库文件夹
- 一键添加 Windows 系统字体目录 `C:\Windows\Fonts`
- 系统字体和自选字体分开标记，可用“筛选来源”分别查看
- 扫描 `.ttf`、`.otf`、`.ttc`、`.otc`
- 显示来源、风格、中文名、英文名、样式、文件名、路径
- 支持中文、英文、拼音和缩写搜索
- 支持按风格下拉筛选，不需要手动输入分类名
- 支持人工修改选中字体的风格分类，并保存到 `font_manager_data.json`
- 手动标注会同步到同一字体家族的不同粗细/字重
- 默认预览文本：`人间万事自有温柔归期 / Hello 123`
- 打开字体所在位置、复制字体文件路径
- 自动生成 `font_manager_error.log` 报错文件

## 运行

```powershell
cd C:\Users\guoxy\Documents\字体中英文对照
python -m pip install -r requirements.txt
python font_manager.py
```

## 使用

1. 点击“添加字体文件夹”，选择你的自选字体库。
2. 如果要扫描系统字体，点击“添加系统字体”。
3. 等待后台扫描完成。
4. 用搜索框、筛选来源、筛选风格来查找字体。
5. 选中字体后可以预览、复制路径、打开所在位置，或保存人工分类标注。

## 系统字体说明

Windows 的 `C:\Windows\Fonts` 是特殊字体视图，普通文件夹选择窗口里不一定容易选到，所以工具提供“添加系统字体”按钮。

系统字体不会混入自选字体来源。点击系统字体的“打开所在位置”时，工具会打开 Windows 系统字体视图，并自动复制该字体文件路径。

## 备注

- `font_manager_data.json` 是本地缓存，保存字体库路径、系统字体开关、扫描索引和人工标注。
- `font_manager_error.log` 是报错文件，遇到问题可以打开后把内容发给开发者排查。
- `font_manager_backup_before_categories.py` 是加入风格分类前的备份版本。
- `font_manager_backup_current_20260604_152829.py` 是当前功能阶段的备份版本。
- “重新分类”只会重新计算非人工标注的记录，不会覆盖你手动保存过的分类。
