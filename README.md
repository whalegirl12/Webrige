# Webrige

Webrige 是 Windows 上的微信桥接程序。它把已接入会话里的消息和附件交给本机的 DeepSeek Harness，再把回复和任务成果发回微信。可以自己选人设、调整模型和推理档位，也可以让助理用工具处理文件。

## 下载和使用

从 [Releases](https://github.com/Banan1cee/Webrige/releases) 下载 Windows x64 安装程序。

1. 打开 DeepSeek Harness，登录并选定工作区。
2. 在桌面微信登录后打开 Webrige，在「微信桥接」启动桥接并接入要使用的会话。
3. 在「人设」载入预设。修改职业、外观、性格、背景和说话方式后，点「保存人设」。
4. 可以从微信发来图片或文档，再说明要如何处理。如果需要回传，在任务里明确说「把修改后的文件发给我」。

初次配置、回复权限、语音和诊断说明见 [使用说明](使用说明.txt)。Codex、豆包和 WorkBody 已有引擎接入点，当前使用 DeepSeek Harness。

## 从源码构建

在 Windows x64 上准备 Inno Setup、.NET 10 SDK、Node.js 24.22.3，以及带有微信桥接依赖的 Python 3.12 x64 运行目录。Python 依赖清单见 [requirements.txt](transport-source/bridge/requirements.txt)，WeChat Auto 的固定源码与哈希在 vendor 目录内。

    .\build.ps1 -Output .\artifacts -InnoCompiler 'C:\Tools\Inno Setup\ISCC.exe' -PythonRuntime 'C:\Tools\WebrigePython' -NodeRuntime 'C:\Tools\Node24\node.exe' -StageDirectory stage-release

构建产物在 artifacts 目录中。要单独验证暂存目录，可以运行 Webrige.exe --self-test，再设置 WEBRIGE_TEST_STAGE 指向同一目录并用随包的 Python 执行 verify.py。

## 许可证

Webrige 使用 [AGPL-3.0](LICENSE)。人设和 Windows 微信桥接基于 [Whale Girl](https://github.com/Banan1cee/whale_girl) 的代码。第三方组件及其许可证见 [NOTICE.txt](NOTICE.txt) 和各组件目录。
