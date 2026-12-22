# 铁路工程地质智能遥感解译系统 QGIS 插件

这是一个面向 QGIS 3.44+ 的语义分割插件，可对当前栅格图层或本地影像执行基于 PyTorch bundle 的遥感滑坡 / 地物语义分割，并将结果组织为“类别栅格 -> 草稿矢量 -> 最终成果”的人工编辑流程。推理生成草稿层后，插件支持基于 SAM2.1 Base+ 的 AI 辅助编辑，用正负点提示生成 mask 预览，并将结果追加到现有草稿图层。

插件主体位于 `land_cover_classification/` 目录下。可用 PyTorch bundle 默认放在 `land_cover_classification/models/semantic_segmentation/`；SAM2 权重默认放在 `land_cover_classification/models/sam2/`。

模型和权重由外部提供并被 `.gitignore` 忽略。因此远端仓库只保留 `.gitkeep` 是正常状态，不代表本机模型目录为空；模型配置或推理问题应以本机实际存在的 bundle 为准。

## GeoAgent 内网解译服务（试点）

在 [agent_service/](agent_service/) 中独立部署十个 HTTP 工具。通过已登记的影像编号提交整图任务，滑坡使用专用模型及可选 DEM，其他已开放目标使用 SAM3。支持分类统计、对象追问、叠加预览及 GeoPackage、CSV 和滑坡分类栅格下载。服务不连接桌面项目，不改变插件离线工作方式。

参见[试点部署与平台接入](docs/agent_service.md)、[接口说明](docs/agent_api.md)、[验证记录](docs/agent_validation.md)和[双模型性能与复测方法](docs/performance.md)。输出为待复核候选成果。铁骥实际接入和真实遥感分类型精度尚待验收。

## 主要功能

- 扫描模型根目录下带 `manifest.json` 的 PyTorch 语义分割 bundle，并在模型下拉框中列出；bundle 子目录名由外部模型提供方决定，不作为兼容性判断条件。
- 使用插件统一运行环境 `vendor/sam_runtime/venv/` 子进程执行 PyTorch 主推理和 SAM AI 编辑，QGIS 主进程不导入 `torch`；启动插件、打开主面板时立即检查 venv 是否存在，缺少时弹出安装引导；点击推理或 AI 编辑不再触发安装弹窗。
- 输入支持 JPEG、PNG、GeoTIFF、ENVI `.dat/.img` 与 ERDAS Imagine `.img`；`.ige` 作为同名 `.img` 的伴随入口。插件按 GDAL 实际驱动识别 `ENVI`/`HFA`，统一 runtime 不能直读时会以可取消任务转换为会话级 tiled BigTIFF。
- 当前草稿工作流固定处理 `landslide` 类别：启动推理前会在 `manifest.json` 的类别列表中以大小写不敏感方式查找唯一的 `landslide`。如同时声明 `landslide_class_id`，其值必须与该类别索引一致；缺失、重复或冲突会在启动子进程前失败。
- 生产推理采用“核心区 + halo”流式处理：输入影像通过有限 `rasterio.windows.Window` 读取，DEM 只重投影到当前局部格网，并调用 bundle 内 `dem_factors.py` 计算局部派生因子。
- 除全图推理外，已地理配准的影像可按当前画布范围或绘制的闭合范围推理。画布范围会转换到影像 CRS 并与影像求交；ROI 的核心计算只覆盖交集，halo 可为上下文越过 ROI 边界，未计算区域不会被当作有效推理数据。
- 支持 GPU 推理，并在 CUDA 不可用时自动降级到 CPU；CPU 路径使用更小 tile 保护内存。
- 概率、类别与中间结果直接按窗口写入 tiled GeoTIFF，不保留整幅 DEM、DEM 因子栈、概率图、标签图或连通域数组。
- 对 landslide 概率执行 threshold、形态学、填洞、跨块连通域、最小面积过滤，以及 slope、relief、TPI 三条 DEM 规则后处理；全局组件通过磁盘中间栅格归并，避免在块边界截断对象。
- 每次推理写出单波段类别 GeoTIFF 和 `<output>.postprocess.json` 审计文件；栅格矢量化使用类别波段作为 mask，避免生成整幅背景多边形。
- 自动将类别栅格矢量化为草稿图层，支持编辑后导出 `Raster (GeoTIFF)`、`Vector (Shapefile)` 或 `Vector (DXF / CAD)`。
- AI 辅助编辑使用独立 SAM worker 子进程，支持左键正样本点、右键负样本点、撤销、清空、停止和“回到 AI 点选模式”。

## 安装

当前为 1.0.0-rc1 候选版。请先阅读[部署步骤](docs/deployment.md)、[兼容性与回归记录](docs/compatibility.md)和[故障排查](docs/troubleshooting.md)。维护者使用[白名单构建](docs/release.md)，不要直接分发开发目录。

1. 安装 QGIS 3.44+。
2. 将 `land_cover_classification/` 目录部署到 QGIS 插件目录。
3. 运行 `land_cover_classification/vendor/sam_runtime/create_sam_venv.bat` 或 `bash land_cover_classification/vendor/sam_runtime/create_sam_venv.sh` 创建插件统一运行环境，也可在打开插件后的安装引导中点击“开始安装”。
4. 将训练仓导出的 PyTorch bundle 子目录放入 `land_cover_classification/models/semantic_segmentation/`。
5. 如需使用 AI 辅助编辑，准备 `land_cover_classification/models/sam2/sam2.1_hiera_base_plus.pt`。
6. 如需 SAM3 智能识别和精修，将权重放在 `land_cover_classification/models/sam3/sam3.pt`，然后打开插件。详见 [SAM3 操作](docs/sam3_trial.md)。
7. 重启 QGIS，并在插件管理器中启用“铁路工程地质智能遥感解译系统”。

安装入口下载固定的独立 CPython 3.12.12（构建 20251014），创建唯一 venv；不依赖 QGIS/系统 Python。缺少环境时插件可引导安装，也可手动执行 `.bat` 或 `bash create_sam_venv.sh`，实时日志和取消使用相同流程。通用包默认清华镜像，`PIP_INDEX_URL` 可覆盖；Windows/Linux 保留隔离的 `SAM_TORCH_*` 源与 CUDA/CPU 回退，macOS 使用官方 PyPI 并按 CPU 验证。macOS Intel 当前存在官方 Torch/SAM2 依赖冲突。已有环境只验证，不自动删除、修复或重装；模型由外部提供。平台实测范围、固定资产和日志位置见 [安装文档](docs/install.md)。

更详细的模型目录说明见 [`docs/model_layout.md`](docs/model_layout.md)。开发入口、安装调用关系和本地代码索引维护见 [`docs/development.md`](docs/development.md)。

## 使用流程

1. 在 `模型推理` 页签中选择 PyTorch bundle 和输入图层或本地影像；DEM 文件为可选项，允许部分覆盖。
2. 点击“运行”执行全图推理；已地理配准的影像也可在 `模型推理` 页签点击“按当前画布范围推理”，仅刷新当前视图与输入影像相交的范围。
3. 基础参数校验通过后，插件检查 PyTorch 统一运行环境，生成类别 GeoTIFF、后处理审计 JSON，并把结果融合到会话草稿。
4. 选择影像和推理完成后均保持当前页签；需要编辑时手动打开 `草稿编辑`，可手动编辑、使用 AI 追加对象，或在未发生后续修改前撤销最近一次模型推理融合。
5. 在 `导出` 页签中选择格式和目录，点击“导出结果”从当前草稿导出最终成果。

插件不在正常运行前额外执行一遍用户侧“干跑”。点击运行后，生产流程直接按窗口读取和处理；开发验证应使用合成小栅格、伪超大元数据和 mock 断言，不应把真实超大影像完整推理作为定位问题的前置条件。

## 仓库结构

```text
semantic_segmentation/
|-- README.md
|-- LICENSE
|-- docs/
|   |-- install.md
|   `-- model_layout.md
`-- land_cover_classification/
    |-- __init__.py
    |-- land_cover_classification.py
    |-- land_cover_classification_dialog.py
    |-- land_cover_classification_dialog_base.ui
    |-- ai_edit_controller.py
    |-- draft_session.py
    |-- export_service.py
    |-- inference_controller.py
    |-- pytorch_inference_core.py
    |-- pytorch_streaming.py
    |-- pytorch_inference_runner.py
    |-- pytorch_deps_check.py
    |-- raster_input_adapter.py
    |-- model_scan.py
    |-- sam_deps_check.py
    |-- sam_worker.py
    |-- sam3_deps_check.py
    |-- sam3_worker.py
    |-- ai_segment_tool.py
    |-- test/
    |-- vendor/
    |   `-- sam_runtime/      # 插件统一运行环境
    `-- models/
        |-- semantic_segmentation/
        |-- sam2/
        `-- sam3/
```

## 大影像与 DEM 注意事项

- 原始输入始终是 QGIS 图层、草稿和导出参考；fallback BigTIFF 只传给 PyTorch/SAM 子进程，切换影像或关闭插件时删除。转换缓存按主文件及 `.hdr/.ige` 等伴随文件的大小和修改时间失效。
- 输入影像和 DEM 可以使用不同 CRS，但必须具有有效地理参考并存在空间交集；米制 DEM 因子还要求输入影像 CRS 单位为米。
- DEM 的 NoData 会在每个局部窗口内处理。运行时会先把 rasterio 返回的 `MaskedArray` 转换为带 NaN NoData 的普通 `float32` 数组，再执行局部重投影，避免不同 rasterio/GDAL 版本把有效窗口误判为全 NoData。
- 如果提示“当前推理块范围内未获得有效 DEM 高程”，不等同于两幅栅格一定没有空间交集；还应检查交叠区域是否全为 NoData、CRS 是否正确，以及 DEM 是否能被正常重投影。
- 插件对生产中间栅格、类别栅格和编辑后导出的 GeoTIFF 自动使用 BigTIFF；不提供文件大小上限开关，也不要求用户预估压缩后的文件大小。
- 流式设计限制的是 Python 峰值内存，不保证大影像处理很快。高度碎片化的结果可能增加磁盘组件元数据、SQLite 临时空间和矢量化耗时。

## 按当前画布范围推理

“按当前画布范围推理”要求输入影像具有有效地理参考、CRS 和空间范围。插件会将当前画布范围转换到输入影像 CRS，与影像范围求交后向外取整为像素窗口；若没有有效交集，会提示错误，绝不会退化为全图推理。

局部推理仍输出与参考影像同网格的临时栅格：ROI 外的概率与辅助有效性掩膜会显式标记为 NoData / 无效，核心窗口不会越出 ROI，只有为模型和 DEM 因子提供上下文的 halo 可以越界。审计 JSON 会记录推理模式、ROI 边界、CRS、像素窗口与 halo。

融合时，插件仅用新的候选结果替换 ROI 内 `origin=inference` 的区域；ROI 外的既有模型结果，以及所有 `origin=user` 的 AI 和手工编辑区域都会保留。因此可连续在不同画布范围补推理，而不会抹掉已确认的草稿。

## 许可

本项目以 Apache License 2.0 发布，详见 [`LICENSE`](LICENSE)。统一运行环境中的第三方依赖遵循各自上游许可证。

## 本地项目与草稿工作流

从“项目”页新建或打开项目目录，然后选择影像和可选 DEM。日常编辑、保存、恢复和导出均无需后端服务或 PostgreSQL。原始输入不复制到项目；项目内部引用使用相对路径，可以整体移动项目目录。外部输入缺失时可先打开项目查看保存状态，再重新定位同一影像。

项目元数据存放于 `project.sqlite`；影像的工作 generation 和不可变快照分别位于 `images/<image_uuid>/working/`、`snapshots/`。同一项目只允许一个可写实例。关闭插件不会删除项目中的草稿。详见 [本地项目存储实现](land_cover_classification/local_project.py)。

主推理保留 `background=0` 和 `landslide=1`，SAM3 的其他类别按名称分配编号并分色。AI 与手工修改保存为 `origin=user`，模型结果为 `origin=inference`，按“用户区域 ∪ (最新推理区域 - 用户区域)”融合。局部推理仅替换 ROI 内的模型区域；SAM 负点只约束当前预览，不产生持久化排除区域。

每次 AI 追加、原生编辑提交或模型融合，先生成并校验新 GeoPackage，再复用同一可见草稿层切换数据源。写入或切换失败时保留原草稿。SAM2、SAM3 单对象编辑先在系统临时目录生成会话草稿，画布更新后在后台写入项目工作文件和自动恢复快照。显示“正在写入自动恢复快照”时可继续点选，异常断电或强制退出只能保证恢复到上一次登记成功的版本。

手动保存会等待后台任务并确认当前快照，同一修订不重复复制。切换影像、打开恢复管理或正常退出时也会等待尚未完成的写入。如果自动恢复登记失败，请保留窗口并重试保存。恢复管理展示手动历史、恢复前保留点和最新未手动确认的自动恢复。未提交编辑缓冲不承诺崩溃恢复。需要移动或备份整个项目目录时，请先正常关闭项目，让 SQLite 完成写入。

切换项目或影像前自动保存，失败停止切换；退出为尽力本地保存，失败保留工作文件并记录路径。影像移除仅解除工作关联，重新加入沿用原 UUID 和草稿。有效零要素草稿也可保存、预览及导出。

导出与本地保存独立：GeoTIFF 使用参考网格上的 0/1 tiled BigTIFF；Shapefile 和 DXF 不泄露 `origin`、`run_id` 或 `feature_uuid`。Shapefile 保留 3 个公开分类字段及 17 个标准成果字段；`tid` 为影像 UUID.hex，`mj` 为 WGS84 椭球平方米面积，项目制图者写入 `ztz`，其余标准字段保持 NULL。

选择当前影像的非空草稿后，点击“上传成果”，搜索并选中项目下的第二层阶段，点击“确认上传”。插件提交当前编辑，将整层滑坡转为 WGS84 经纬度 SHP 并压缩推送。上传独立于本地保存及文件导出。提示“上传成功”表示接口受理，后台发布结果在外部系统查看。详见[上传说明](docs/local_project.md#导出与上传入口)。

部署配置集中在 `upload_config.py`。默认 `DEBUG = True` 连接测试环境，改为 `False` 后重启插件所在的 QGIS 使用正式网关。源码和安装包包含可用于管理员认证的签名，网关使用 HTTP，仅限可信内网和受控分发，不要公开配置或记录签名与 Token。
