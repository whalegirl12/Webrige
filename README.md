# Webrige

Webrige 是 Windows 上的微信桥接程序。它把已接入会话里的消息和附件交给本机的 DeepSeek Harness，再把回复和任务成果发回微信。可以自己选人设、调整模型和推理档位，也可以让助理用工具处理文件。

## 下载和使用

从 [Releases](https://github.com/Banan1cee/Webrige/releases) 下载 Windows x64 安装程序。

1. 打开 DeepSeek Harness 官方桌面版或 Anywhere Labs DSH Desktop，登录并选定工作区。
2. 在桌面微信登录后打开 Webrige，在「微信桥接」启动桥接并接入要使用的会话。
3. 在「人设」载入预设。修改职业、外观、性格、背景和说话方式后，点「保存人设」。
4. 可以从微信发来图片或文档，再说明要如何处理。如果需要回传，在任务里明确说「把修改后的文件发给我」。

初次配置、会话权限、主人审批、语音和诊断说明见 [使用说明](使用说明.txt)。普通会话默认可聊天和看图，仍在只读的隔离引擎中运行。开放会话附件后，可处理该会话提交的文件。主人私聊可使用 DeepSeek Harness、Codex、豆包或 WorkBuddy。桌面客户端任务依赖应用版本暴露的 Windows 无障碍控件。

使用 Anywhere Labs DSH Desktop 时，在 Webrige 里选「DeepSeek Harness」引擎。Webrige 会尝试通过开始菜单发现自定义目录里的安装，也可在「模型与推理 → 高级设置 → 选择引擎程序」手动选择 `DSH Desktop.exe`。

## 从源码构建

在 Windows x64 上准备 Inno Setup、.NET 10 SDK、Node.js 24.22.3，以及带有微信桥接依赖的 Python 3.12 x64 运行目录。Python 依赖清单见 [requirements.txt](transport-source/bridge/requirements.txt)，WeChat Auto 的固定源码与哈希在 vendor 目录内。

    .\build.ps1 -Output .\artifacts -InnoCompiler 'C:\Tools\Inno Setup\ISCC.exe' -PythonRuntime 'C:\Tools\WebrigePython' -NodeRuntime 'C:\Tools\Node24\node.exe' -StageDirectory stage-release

构建产物在 artifacts 目录中。要单独验证暂存目录，可以运行 Webrige.exe --self-test，再设置 WEBRIGE_TEST_STAGE 指向同一目录并用随包的 Python 执行 verify.py。

## 贡献与致谢

Webrige 的微信桥接、人设、语音和朋友圈功能复用了鲸鲸 / Whale Girl 的代码。感谢共同打造和维护原项目的作者与社区。 [鲸鱼女孩团队分工](https://github.com/Banan1cee/whale_girl/blob/main/website/content/team.json) · [原项目署名与许可](https://github.com/Banan1cee/whale_girl/blob/main/docs/NOTICE.md)

### 鲸鱼女孩共同作者

- **Banan1cee** 发起鲸鱼女孩，开发语音功能和插件系统，并发起 Webrige。 [GitHub](https://github.com/Banan1cee)
- **MUCI（Muzi0336）** 参与鲸鱼女孩的内核架构、桌面启动器、自动化构建与测试，推动人设模块化和预设管理。 [GitHub](https://github.com/Muzi0336) · [人设与预设改动](https://github.com/Banan1cee/whale_girl/pull/159)
- **zhengzhou（xmuzhou）** 参与鲸鱼女孩的记忆系统、对话预算和视觉模型接入，并改进微信桥接的异常处理和执行回执。 [GitHub](https://github.com/xmuzhou) · [微信桥接修复](https://github.com/Banan1cee/whale_girl/commit/c548f4d)

也感谢 **lx-1203** 为原项目贡献代码，和 **Xiaokun2233** 为原项目实现群聊连续消息合并。 [原项目社区致谢](https://github.com/Banan1cee/whale_girl/blob/main/website/content/team.json) · [群聊消息合并](https://github.com/Banan1cee/whale_girl/pull/157)

### 微信自动化上游

- **fanyuantaier 和 WeChat Auto 社区** 维护了 Webrige 随包使用的 `wechatauto-replica 1.3.0.2`，提供微信消息监听、图片和文件读取、窗口定位及桌面自动化。 [项目源码](https://github.com/fanyuantaier/wechatauto-replica) · [版本记录](https://pypi.org/project/wechatauto-replica/#description)
- **cluic 和 wxauto 社区** 开发了 Windows 微信自动化项目 wxauto，WeChat Auto 沿用了其自动化思路。 [项目源码](https://github.com/cluic/wxauto)
- **WeChat Auto 的测试与修复贡献者** 包括 vesio（UIA 控件树）、nanshanjack（窗口锁问题）、maozhitao12450（图片下载问题）、uiharukazari0105 和 WrenZephyrSol（语音及消息分片问题）、wenjiavv（布局和发送验证）、tryqylz（发送者识别），以及 dhz1145（窗口定位、多账号安全与发送验证）。 [随包上游致谢与版本记录](vendor/wechatauto/dist-info/METADATA)

### 运行时、开源依赖和外部服务

| 项目 | 在 Webrige 中的用途 |
| --- | --- |
| Python、Node.js、Microsoft .NET / WPF | Python 运行桥接和本地服务，Node.js 运行人设逻辑，.NET / WPF 提供 Windows 界面和语音组件。 |
| pywin32、uiautomation、comtypes、winsdk | 连接 Windows API、读写微信界面控件，以及使用系统 OCR。 |
| pyperclip、PyAutoGUI、MouseInfo、PyGetWindow、PyMsgBox、PyRect、PyScreeze、PyTweening、Colorama | 提供剪贴板、窗口与输入、截图及诊断输出能力。 |
| Pillow、NumPy、OpenCV、FFmpeg 和 imageio-ffmpeg | 处理微信图片、预览截图，以及媒体格式转换。 |
| NAudio、silk-python、VB-Audio Cable | NAudio 负责 Windows 音频设备和播放，SILK 解码库用于微信语音转写，可选的 VB-CABLE 提供录制微信语音时所需的虚拟声卡。 |
| pypdf | 读取 PDF、选页另存和填写表单。 |
| Requests、urllib3、certifi、charset-normalizer、idna | 支持 HTTP 请求、证书验证及字符和域名处理。 |
| cryptography、cffi、pycparser、zstandard、psutil | 支持加密数据读取、原生接口、压缩数据处理和 Windows 进程检测。 |
| Inno Setup、pip、setuptools、wheel | 构建 Windows 安装程序及管理 Python 依赖。 |
| DeepSeek Harness、Agent Client Protocol（ACP） | Webrige 通过 ACP 与用户单独安装的 Harness 交换会话消息、附件和工具结果。 |
| DeepSeek、阿里云百炼、BreezeBlue、MiniMax、硅基流动 | 提供可配置的语音识别或合成服务。 |

[微信桥接依赖清单](transport-source/bridge/requirements.txt) · [NAudio](https://github.com/naudio/NAudio) · [pypdf](https://github.com/py-pdf/pypdf) · [VB-Audio Cable](https://vb-audio.com/Cable/) · [DeepSeek Harness ACP](https://github.com/deepseek-ai/deepseek-harness/tree/master/packages/acp/acp)

## 许可证

Webrige 使用 [AGPL-3.0-only](LICENSE)。上游声明与组件许可证见 [NOTICE.txt](NOTICE.txt) 和各组件目录。
