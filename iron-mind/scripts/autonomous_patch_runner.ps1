# Dual-Gated Autonomous Execution Engine
# Parses data/staged_patch.json, runs Gate 1 pre-flight verification,
# optionally invokes Claude Code headlessly, then runs Gate 2 python
# compile checks with git rollback on failure.

param(
    [string]$StagedPatchPath = "data/staged_patch.json",
    [bool]$Gate1Verify = $true,
    [bool]$HeadlessMode = $true
)

$ErrorActionPreference = "Stop"

function Write-Banner {
    param([string]$Message)
    $line = "=" * 80
    Write-Host $line -ForegroundColor Cyan
    Write-Host "  $Message" -ForegroundColor Cyan
    Write-Host $line -ForegroundColor Cyan
}

function Normalize-LineEndings {
    param([string]$Text)
    if ($null -eq $Text) { return "" }
    return ($Text -replace "`r`n", "`n")
}

Write-Banner "Dual-Gated Autonomous Execution Engine"

# Step 1: Load and parse the staged patch JSON.
if (-not (Test-Path -LiteralPath $StagedPatchPath)) {
    Write-Error "Staged patch file not found: $StagedPatchPath"
    exit 1
}

try {
    $patch = Get-Content -Raw -LiteralPath $StagedPatchPath | ConvertFrom-Json
} catch {
    Write-Error "Failed to parse $StagedPatchPath as JSON: $_"
    exit 1
}

if ($null -eq $patch.files -or $patch.files.Count -eq 0) {
    Write-Error "Staged patch contains no files to apply."
    exit 1
}

Write-Host "[PIPELINE] Ingested patch: $($patch.blueprint_id) (staged at $($patch.staged_at))" -ForegroundColor Green
Write-Host "[PIPELINE] File count: $($patch.files.Count)" -ForegroundColor Green

# Step 2: Gate 1 pre-flight text verification.
if ($Gate1Verify) {
    Write-Host "[GATE 1] Running pre-flight contextual verification..." -ForegroundColor Yellow

    foreach ($file in $patch.files) {
        $path = $file.file_path
        $action = $file.action

        if ([string]::IsNullOrWhiteSpace($path)) {
            Write-Error "[GATE 1 FAIL] Patch entry missing file_path"
            exit 2
        }

        if (-not (Test-Path -LiteralPath $path)) {
            if ($action -eq "modify") {
                Write-Error "[GATE 1 FAIL] Target file missing for modify action: $path"
                exit 2
            }
            Write-Host "  - OK new file to create: $path" -ForegroundColor Gray
            continue
        }

        if ($action -eq "modify") {
            $content = Normalize-LineEndings (Get-Content -Raw -LiteralPath $path)
            $target  = Normalize-LineEndings $file.target_content

            if ([string]::IsNullOrEmpty($target)) {
                Write-Error "[GATE 1 FAIL] target_content empty or missing for $path"
                exit 2
            }

            if (-not $content.Contains($target)) {
                Write-Error "[GATE 1 FAIL] target_content block not found in $path"
                exit 2
            }
        }

        Write-Host "  - Verified: $path" -ForegroundColor Gray
    }

    Write-Host "[GATE 1 OK] Pre-flight checks passed." -ForegroundColor Green
}

# Step 3: Build the instruction prompt for Claude Code.
$verificationLine = ""
if ($null -ne $patch.verification_commands) {
    $verificationLine = ($patch.verification_commands -join "; ")
}

$instructionLines = @(
    "INGEST DIRECTIVE: Parse the staged patch at '$StagedPatchPath' and apply each entry in the files array.",
    "",
    "Execution contract:",
    "1. For action=modify, locate target_content verbatim and replace it with replacement_content.",
    "2. For action=create, write file_content to the new file_path.",
    "3. Do not touch any file not listed in the patch.",
    "",
    "Verification commands to run after edits:",
    "  $verificationLine"
)
$instruction = $instructionLines -join "`n"

$tempInstructionPath = "data/claude_instruction.txt"
Set-Content -LiteralPath $tempInstructionPath -Value $instruction -Encoding UTF8

# Step 4: Headless Claude Code invocation.
if ($HeadlessMode) {
    Write-Host "[RUNNER] Invoking Claude Code headlessly..." -ForegroundColor Magenta

    $claudeExitCode = 0
    try {
        & claude -p $instruction
        $claudeExitCode = $LASTEXITCODE
    } catch {
        Write-Error "Failed to invoke Claude Code: $_"
        Remove-Item -LiteralPath $tempInstructionPath -Force -ErrorAction SilentlyContinue
        exit 3
    }

    if ($claudeExitCode -eq 0) {
        Write-Host "[RUNNER OK] Claude Code exited with code 0." -ForegroundColor Green
    } else {
        Write-Warning "[RUNNER WARN] Claude Code exited with code $claudeExitCode"
    }
} else {
    Write-Host "[MANUAL] Headless mode disabled. Prompt written to $tempInstructionPath" -ForegroundColor Yellow
}

# Step 5: Gate 2 python compilation check with git rollback on failure.
Write-Host "[GATE 2] Running python compilation checks..." -ForegroundColor Yellow

$pyFiles = @()
foreach ($file in $patch.files) {
    if ($file.file_path -like "*.py") {
        $pyFiles += $file.file_path
    }
}

$gate2Failed = $false
if ($pyFiles.Count -gt 0) {
    $compileArgs = @("-m", "py_compile") + $pyFiles
    & python @compileArgs
    $pyExit = $LASTEXITCODE
    if ($pyExit -ne 0) {
        $gate2Failed = $true
        Write-Host "[GATE 2 FAIL] py_compile exited with code $pyExit" -ForegroundColor Red
    } else {
        Write-Host "[GATE 2 OK] py_compile succeeded for $($pyFiles.Count) file(s)." -ForegroundColor Green
    }
} else {
    Write-Host "[GATE 2 SKIP] No python files in patch." -ForegroundColor Gray
}

if ($gate2Failed) {
    Write-Host "[ROLLBACK] Reverting patched files via git checkout..." -ForegroundColor Red

    foreach ($file in $patch.files) {
        $path = $file.file_path
        & git checkout -- $path 2>$null
        if ($LASTEXITCODE -eq 0) {
            Write-Host "  - Rolled back: $path" -ForegroundColor Gray
        } else {
            Write-Warning "  - git checkout failed for: $path"
        }
    }

    Remove-Item -LiteralPath $tempInstructionPath -Force -ErrorAction SilentlyContinue
    Write-Banner "Gate 2 failure: patch rolled back"
    exit 4
}

Remove-Item -LiteralPath $tempInstructionPath -Force -ErrorAction SilentlyContinue
Write-Banner "Dual-Gated Autonomous Execution Complete"
exit 0
