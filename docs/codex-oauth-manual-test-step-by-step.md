# Codex OAuth 手动测试指南

本指南用于在明确授权的 disposable ChatGPT/Codex 测试账号上，手动验证
OpenWorker 的 Codex OAuth 与 subscription transport。真实测试不会在普通 CI
中执行，也不能使用生产账号或生产项目目录。

## 0. 安全规则

- 只使用授权的 disposable 测试账号。
- 只在 loopback 上启动服务，不要使用 `--host 0.0.0.0`。
- 不要把 access token、refresh token、authorization code、PKCE verifier、完整 OAuth URL、Bearer header 或 raw upstream response 粘贴到聊天、issue、截图或日志中。
- 不要把 token 直接写入命令历史。优先使用已完成 OAuth 的显式 state directory。
- 不要把 live 测试连接到生产项目目录；所有工具操作必须发生在 `temp/codex-live-project`。
- 真实 subscription endpoint、model ID、header/body contract 仍是 provisional；没有授权 contract 时不要猜测或固化它们。

## 1. 准备环境

在 repository root 打开 PowerShell：

```powershell
Test-Path -LiteralPath ".venv\Scripts\openworker-server.exe"
Test-Path -LiteralPath "surfaces\gui\package.json"
Test-Path -LiteralPath "temp"
New-Item -ItemType Directory -Force -Path "temp\codex-live-project" | Out-Null
```

如果第一条返回 `False`，先按照项目环境说明建立 virtualenv；不要继续 live 测试。

确认 live 测试变量。以下值必须由测试负责人确认，不要从 fixture 推断：

```powershell
$env:COWORKER_PORT = "8765"
$env:CODEX_EXPERIMENTAL = "1"
$env:CODEX_TRANSPORT = "subscription"
$env:CODEX_SUBSCRIPTION_ENDPOINT = "https://chatgpt.com/backend-api/codex/responses"
$env:CODEX_SUBSCRIPTION_ORIGINATOR = "openworker"
$env:CODEX_SMOKE_MODEL = "<account-actually-entitled-model>"
```

如果 endpoint、originator 或 model 尚未获得 operator approval，先停止在这里，
只执行 dry-run，不要发送真实请求。

## 2. 启动 OpenWorker server

启动一个单独的 PowerShell 窗口，并保持它运行：

```powershell
$env:COWORKER_PORT = "8765"
Test-Path -LiteralPath "temp\codex-live-project"
& ".venv\Scripts\openworker-server.exe" `
  --cwd "$pwd\temp\codex-live-project" `
  --port 8765
```

预期结果：server 在 `127.0.0.1:8765` 监听。若出现
`KeyError: 'pydantic.root_model'` 或 dependency import error，修复环境后重新开始，
不要用半启动状态继续测试。

## 3. 启动 GUI 或 API-only 测试

### GUI 测试

另开 PowerShell：

```powershell
Test-Path -LiteralPath "surfaces\gui\package.json"
Set-Location -LiteralPath "surfaces\gui"
npm run dev
```

打开 Vite 输出的 localhost URL，进入 Models/Providers，选择
`ChatGPT / Codex (OAuth)`。

### API-only 测试

如果不使用 GUI，以下请求可启动 OAuth：

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri "http://127.0.0.1:8765/v1/providers/openai-codex/login" `
  -Headers @{ Origin = "http://localhost:5173" }
```

预期结果：浏览器打开授权页面，并返回 `ok: true` 与 authorization URL。
authorization URL 只能用于当前浏览器流程，不要复制或记录它。

## 4. 完成 OAuth 登录

1. 在浏览器完成登录和 MFA。
2. 确认授权页最终跳转到：

   ```text
   http://127.0.0.1:8765/codex/callback
   ```

3. 浏览器页面应显示 sign-in success。
4. 不要复制完整 callback URL；尤其不要记录 `code` 或 `state` 的真实值。
5. 返回 GUI，确认状态先变为 signed in，但不要把 signed in 当成 model ready。

### 远程浏览器或 headless callback

如果浏览器不在 server 所在机器上，只把最终 loopback callback URL 临时粘贴到
本机 GUI 的 `Remote browser callback` 输入框，点击 `Complete`。也可以调用：

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri "http://127.0.0.1:8765/v1/providers/openai-codex/callback" `
  -Headers @{ Origin = "http://localhost:5173"; "Content-Type" = "application/json" } `
  -Body '{"callback_url":"http://127.0.0.1:8765/codex/callback?code=REDACTED&state=REDACTED"}'
```

上面的 `REDACTED` 只是文档占位符。不要把真实 code/state 放进脚本文件、shell
history 或报告。该 endpoint 只接受 loopback callback URL，不接受
`access_token`、`refresh_token`、`id_token`、`authorization` 或未知字段。

## 5. 检查非敏感 OAuth status

```powershell
$status = Invoke-RestMethod `
  -Uri "http://127.0.0.1:8765/v1/providers/openai-codex/status" `
  -Headers @{ Origin = "http://localhost:5173" }
$status | ConvertTo-Json -Depth 5
```

预期：

- `signed_in` 为 `true`。
- `status` 为 `signed_in` 或明确的 `expired`/`refresh_failed`。
- 不出现 `access_token`、`refresh_token`、Bearer value 或 raw upstream response。
- OAuth login 本身不会使 `model_ready` 自动变为 `true`。

## 6. 选择并验证 subscription model

在 GUI 中选择该测试账号确实 entitled 的 `openai-codex:<model>`。不要默认假设
`chatgpt-4o`、`o3` 或其他 catalog entry 对所有账号可用。

先检查 settings：

```powershell
$settings = Invoke-RestMethod -Uri "http://127.0.0.1:8765/v1/settings"
$settings | ConvertTo-Json -Depth 6
```

预期：

- 当前 `model` 是显式的 `openai-codex:<model>`。
- signed-in 与 model-ready 分开显示。
- 未完成 transport request 前，`model_ready` 应为 `false`。

## 7. Text completion

在 GUI composer 输入：

```text
Reply with exactly: live codex oauth ok
```

检查：

- 请求经过 `openai-codex` provider。
- 没有要求或发送 `OPENAI_API_KEY`。
- 返回成功，并包含指定文本。
- GUI/provider log 没有 token、Bearer header、authorization code 或 raw response。
- 成功完成后 status 的 `verified_models` 包含当前 model，`model_ready` 才可能变为 `true`。

## 8. Streaming completion

输入：

```text
Count from one to three.
```

检查：

- 文本以 streaming chunks 到达，而不是只在最后一次性出现。
- stream 正常结束。
- 若通过 Responses compatibility endpoint 检查 SSE，最后出现 `data: [DONE]` 或该 upstream contract 明确的 completed event。
- 中途取消、EOF 或 error 不应将 model 标记为 ready。

## 9. Read-only tool loop

在 disposable project 中要求模型：

```text
List the files in the current project directory.
```

检查：

1. OpenWorker 收到 tool call。
2. tool 在 OpenWorker 本地 permission/engine 中执行。
3. Codex backend 没有直接执行 OpenWorker tool。
4. tool result 返回模型。
5. 模型产生第二个 final response。

## 10. Approval-controlled write tool

先确认文件不存在：

```powershell
Test-Path -LiteralPath "temp\codex-live-project\live-oauth-proof.txt"
```

要求模型创建文件，内容必须是：

```text
codex oauth approval test
```

检查：

1. approval 出现前文件不存在。
2. 拒绝 approval 时文件仍不存在。
3. 重新执行并批准后文件才出现。
4. 文件内容完全匹配预期。
5. tool result 进入第二个 model turn。

## 11. Refresh / expiry

不要手动编辑真实 SecretStore。优先使用接近 expiry 的 disposable session，或使用
显式 live smoke 的 refresh token path。

手动检查流程：

1. 记录 status 中的 `expires_at`，只记录时间，不记录 credential。
2. 在 token expiry 后发送新的 text request。
3. 检查 provider 是否执行 refresh 并只重试一次 401 request。
4. 确认新请求成功，且 status 没有暴露 token。

如果无法安全观察 expiry，记录：

```text
Refresh path covered by automated tests; live refresh not verified.
```

## 12. Logout 与 profile isolation

在 GUI 点击 Sign out，或调用：

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri "http://127.0.0.1:8765/v1/providers/openai-codex/logout" `
  -Headers @{ Origin = "http://localhost:5173" }
```

检查：

- Codex status 变为 `signed_out`。
- 后续 Codex request 要求重新登录。
- `provider:openai` API-key profile 不受影响。
- 其他 provider 与 connector login state 不受影响。
- 如测试账号切换，新的 account ID 不会复用旧 profile 的 header。

## 13. 运行 opt-in smoke harness

只有完成 OAuth 且拥有明确 source state directory 后才执行。不要设置默认 state
directory，也不要把 token 作为命令参数：

```powershell
$env:COWORKER_LIVE_SMOKE = "1"
$env:CODEX_TRANSPORT = "subscription"
$env:CODEX_SUBSCRIPTION_ENDPOINT = "https://chatgpt.com/backend-api/codex/responses"
$env:CODEX_SUBSCRIPTION_ORIGINATOR = "openworker"
$env:CODEX_SMOKE_MODEL = "<account-actually-entitled-model>"
$env:CODEX_LIVE_SOURCE_STATE_DIR = "<explicit-authorized-state-directory>"

python scripts/live_codex_smoke.py
```

该脚本会复制 Codex profile 到临时 state，结束时删除临时 credential store；不要
附加 raw terminal output。若只想验证流程而不发网络请求：

```powershell
$env:CODEX_SMOKE_DRY_RUN = "1"
python scripts/live_codex_smoke.py
Remove-Item Env:CODEX_SMOKE_DRY_RUN
```

dry-run 不是 live OAuth、entitlement 或 subscription inference evidence。

## 14. 记录脱敏结果

复制 `docs/codex-oauth-live-evidence-template.md` 为日期化报告，只记录：

- UTC 日期与 repository revision。
- transport mode、endpoint host、model ID。
- signed-in、text、stream、tool、approval、logout、refresh 的 pass/fail/unverified。
- safe error category 与 elapsed time。
- 临时 sandbox/state 是否已删除。

可先使用安全 redactor 检查字符串：

```powershell
python -c "from scripts.live_codex_safety import redact; print(redact('callback=http://127.0.0.1:8765/codex/callback?code=REDACTED&state=REDACTED'))"
```

报告中不得出现真实 token、code、state、Bearer header、完整授权 URL、raw response
或未脱敏 account identifier。

## 15. Cleanup

测试完成后：

```powershell
Remove-Item -Recurse -Force -LiteralPath "temp\codex-live-project"
Remove-Item Env:COWORKER_LIVE_SMOKE -ErrorAction SilentlyContinue
Remove-Item Env:CODEX_LIVE_SOURCE_STATE_DIR -ErrorAction SilentlyContinue
Remove-Item Env:CODEX_ACCESS_TOKEN -ErrorAction SilentlyContinue
Remove-Item Env:CODEX_REFRESH_TOKEN -ErrorAction SilentlyContinue
Remove-Item Env:CODEX_SMOKE_DRY_RUN -ErrorAction SilentlyContinue
```

确认 GUI/server 已停止，且没有临时 state directory、token-bearing log 或截图遗留。

## 完成判定

只有真实授权账号同时满足以下条件，才可报告 subscription transport verified：

- OAuth callback 成功。
- no-key text 成功。
- no-key streaming 成功并正常结束。
- read-only tool loop 由 OpenWorker TurnEngine 执行。
- approval-controlled write tool 在批准前确实被阻止。
- tool result 触发第二个 model turn。
- logout 与 profile isolation 成功。
- refresh 被观察成功，或明确记录为 unverified。

单独 OAuth sign-in、fixture、mock、dry-run 或 browser callback 成功，都不能证明
真实 subscription model transport 已验证。
