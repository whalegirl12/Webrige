import { execFile } from 'node:child_process'
import { realpathSync } from 'node:fs'
import { isAbsolute, join, relative, resolve, sep } from 'node:path'
import { promisify } from 'node:util'

export const name = 'webrige-tool-permissions'
export const inject = ['tools']

const READ_ONLY_TOOLS = new Set(['glob', 'grep', 'web_search', 'web_fetch', 'todo_write', 'todo_read',
  'computer_info', 'mcp__webrige_wechat__computer_info', 'ocr', 'mcp__webrige_wechat__ocr'])
const ATTACHMENT_TOOLS = new Set(['mcp__webrige_wechat__ocr', 'mcp__webrige_wechat__document',
  'mcp__webrige_wechat__send_file'])

const run = promisify(execFile)
const steamExit = String.raw`
$ErrorActionPreference = 'Stop'
$interactiveSession = [System.Diagnostics.Process]::GetCurrentProcess().SessionId
function Get-SteamClient {
  Get-Process -Name steam -ErrorAction SilentlyContinue | Where-Object SessionId -eq $interactiveSession
}
$clients = @(Get-SteamClient)
if (-not $clients) { Write-Output 'already_closed'; exit 0 }
$executables = @($clients | ForEach-Object { $_.Path } | Sort-Object -Unique)
if ($executables.Count -ne 1 -or -not $executables[0] -or
    [IO.Path]::GetFileName($executables[0]) -ine 'steam.exe' -or
    -not (Test-Path -LiteralPath $executables[0] -PathType Leaf)) { Write-Output 'unavailable'; exit 0 }
Start-Process -FilePath $executables[0] -ArgumentList '-shutdown' -WindowStyle Hidden
$deadline = [DateTime]::UtcNow.AddSeconds(18)
do {
  $helpers = @(Get-Process -Name steamwebhelper -ErrorAction SilentlyContinue | Where-Object SessionId -eq $interactiveSession)
  if (-not @(Get-SteamClient) -and -not $helpers) { Write-Output 'exited'; exit 0 }
  Start-Sleep -Milliseconds 400
} while ([DateTime]::UtcNow -lt $deadline)
Write-Output 'still_running'
`

export async function exitSteam(signal, runCommand = run) {
  const powershell = join(process.env.SystemRoot || 'C:\\Windows', 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
  const { stdout } = await runCommand(powershell, ['-NoLogo', '-NoProfile', '-NonInteractive', '-Command', steamExit], {
    windowsHide: true, timeout: 25000, signal,
  })
  switch (stdout.trim()) {
    case 'already_closed': return '当前桌面没有运行 Steam 客户端。'
    case 'exited': return 'Steam 客户端已退出，已确认主进程和 Steam WebHelper 进程消失。'
    case 'still_running': throw new Error('已发出 Steam 退出命令，但 Steam 客户端或其辅助进程仍在运行。')
    default: throw new Error('无法确认当前 Steam 客户端的程序位置，未执行退出。')
  }
}

function localRead(workspace, value) {
  if (typeof value !== 'string' || !value || value.includes('\0')) return false
  try {
    const file = realpathSync(resolve(workspace, value))
    const location = relative(workspace, file)
    const sensitive = /(?:^\.env(?:\.|$)|credential|secret|^\.git$|^config\.json$|\.(?:pem|pfx|key)$)/i
    return location && location !== '..' && !location.startsWith('..' + sep) && !isAbsolute(location)
      && !location.split(sep).some(part => sensitive.test(part))
  } catch {
    return false
  }
}

function ask() {
  return {
    kind: 'ask',
    reason: 'Webrige requires local approval for this action.',
    displayReason: { en: 'Webrige requires your approval for this operation.', 'zh-CN': 'Webrige 需要你批准这次工具操作。' },
  }
}

export function apply(ctx, config) {
  const workspace = realpathSync(config.workspace)
  const trusted = config.trusted === true
  const scope = config.scope || 'owner'
  if (scope !== 'owner') {
    // Guards run independently of the approval waterfall and cannot grant
    // access. A Harness lacking this API must fail initialization.
    ctx.tools.guard(exec => scope === 'attachments' && ATTACHMENT_TOOLS.has(exec.name)
      ? undefined : '当前微信会话未开放这项工具。')
    process.stderr.write('WEBRIGE_PERMISSIONS_READY\n')
    return
  }
  if (process.platform === 'win32') {
    ctx.tools.register({
      name: 'exit_steam',
      description: 'Quit the Windows Steam client completely using its shutdown command, then verify the Steam process exited. Use this for requests to close or quit Steam. This tool handles its own single approval. Do not simulate keys, close the window, or try a second method.',
      parameters: { type: 'object', properties: {}, additionalProperties: false },
      output: { schema: { type: 'string' }, render: (_args, value) => [{ type: 'text', text: value }] },
      timeoutMs: 30000,
      async execute(args, execution) {
        if (!args || typeof args !== 'object' || Object.keys(args).length) throw new Error('exit_steam accepts no arguments.')
        return exitSteam(execution.signal)
      },
    })
  }
  ctx.on('tools/pre-execute', (exec, next) => {
    if (exec.name === 'exit_steam') return ask()
    if (exec.name === 'document' || exec.name === 'mcp__webrige_wechat__document') return next()
    if (['send_file', 'pat', 'mcp__webrige_wechat__send_file', 'mcp__webrige_wechat__pat'].includes(exec.name)) return next()
    if (trusted) return next()
    if (exec.name === 'read' || exec.name === 'read_image') {
      const args = exec.arguments
      return localRead(workspace, args?.file_path ?? args?.path) ? next() : ask()
    }
    if (READ_ONLY_TOOLS.has(exec.name)) return next()
    return ask()
  })
  process.stderr.write('WEBRIGE_PERMISSIONS_READY\n')
}
