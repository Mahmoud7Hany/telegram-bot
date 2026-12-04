# Launcher: downloads what the bot needs (first run only), asks for the token once, runs the bot, restarts it if it dies.
$ErrorActionPreference = 'Stop'
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch {}
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.Windows.Forms.Application]::EnableVisualStyles()

$Root  = Split-Path -Parent $MyInvocation.MyCommand.Path
$Tools = Join-Path $Root 'tools'
$Py    = Join-Path $Root 'python'
$Data  = Join-Path $Root 'data'
New-Item -ItemType Directory -Force -Path $Tools, $Py, $Data | Out-Null
$LogFile = Join-Path $Data 'launcher.log'
function Log($m) { try { Add-Content -Path $LogFile -Value ((Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $m) } catch {} }

$script:closing = $false
$script:proc = $null

function Msg($text, $icon = 'Information') {
    [void][System.Windows.Forms.MessageBox]::Show($text, 'بوت تلجرام', 'OK', $icon, 'Button1', 'RtlReading,RightAlign')
}

# only one launcher at a time
$created = $false
$mutex = New-Object System.Threading.Mutex($true, 'Global\HodaTelegramBotLauncher', [ref]$created)
if (-not $created) { Msg 'البوت شغّال بالفعل على الجهاز ده. شوف شريط المهام.' 'Warning'; exit }

$form = New-Object System.Windows.Forms.Form
$form.Text = 'بوت تلجرام'
$form.Size = New-Object System.Drawing.Size(480, 260)
$form.StartPosition = 'CenterScreen'
$form.RightToLeft = [System.Windows.Forms.RightToLeft]::Yes
$form.RightToLeftLayout = $true
$form.Font = New-Object System.Drawing.Font('Segoe UI', 11)
$form.FormBorderStyle = 'FixedSingle'
$form.MaximizeBox = $false

$lbl = New-Object System.Windows.Forms.Label
$lbl.Location = New-Object System.Drawing.Point(15, 15)
$lbl.Size = New-Object System.Drawing.Size(440, 60)
$lbl.Font = New-Object System.Drawing.Font('Segoe UI', 13, [System.Drawing.FontStyle]::Bold)
$form.Controls.Add($lbl)

$lbl2 = New-Object System.Windows.Forms.Label
$lbl2.Location = New-Object System.Drawing.Point(15, 80)
$lbl2.Size = New-Object System.Drawing.Size(440, 50)
$form.Controls.Add($lbl2)

$bar = New-Object System.Windows.Forms.ProgressBar
$bar.Location = New-Object System.Drawing.Point(15, 135)
$bar.Size = New-Object System.Drawing.Size(440, 22)
$form.Controls.Add($bar)

$btn = New-Object System.Windows.Forms.Button
$btn.Text = 'إيقاف البوت وقفل البرنامج'
$btn.Location = New-Object System.Drawing.Point(15, 175)
$btn.Size = New-Object System.Drawing.Size(440, 36)
$btn.Add_Click({ $form.Close() })
$form.Controls.Add($btn)

function Stop-Bot {
    if ($script:proc -and -not $script:proc.HasExited) {
        try { & taskkill.exe /PID $script:proc.Id /T /F | Out-Null } catch {}
    }
}
$form.Add_FormClosing({ $script:closing = $true; Stop-Bot })

function Set-Status($title, $detail = '', $pct = -1) {
    $lbl.Text = $title
    $lbl2.Text = $detail
    if ($pct -ge 0) {
        $bar.Style = 'Continuous'
        $bar.Value = [Math]::Max(0, [Math]::Min(100, [int]$pct))
    } else {
        $bar.Style = 'Marquee'
    }
    [System.Windows.Forms.Application]::DoEvents()
}

function Get-File($url, $dest, $label, $approxBytes) {
    $part = "$dest.part"
    $curl = Join-Path $env:SystemRoot 'System32\curl.exe'
    for ($i = 1; $i -le 3; $i++) {
        if ($script:closing) { return $false }
        if (Test-Path $part) { Remove-Item $part -Force }
        Set-Status $label ('بيبدأ التنزيل... (محاولة ' + $i + ')') 0
        if (Test-Path $curl) {
            $p = Start-Process -FilePath $curl -ArgumentList @('-L', '--fail', '-sS', '-o', "`"$part`"", "`"$url`"") -WindowStyle Hidden -PassThru
            while (-not $p.HasExited) {
                $sz = 0
                if (Test-Path $part) { $sz = (Get-Item $part).Length }
                $pct = 0
                if ($approxBytes -gt 0) { $pct = [Math]::Min(99, [int](100 * $sz / $approxBytes)) }
                Set-Status $label ('نزل ' + [int]($sz / 1MB) + ' ميجا من حوالي ' + [int]($approxBytes / 1MB) + ' ميجا. استنى، ده بيحصل مرة واحدة بس.') $pct
                Start-Sleep -Milliseconds 300
                if ($script:closing) { try { $p.Kill() } catch {}; return $false }
            }
            $p.WaitForExit()
            if ($p.ExitCode -eq 0 -and (Test-Path $part)) { Move-Item $part $dest -Force; return $true }
        } else {
            try {
                Set-Status $label 'بينزّل... (من غير شريط تقدم، استنى شوية)' -1
                Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $part
                Move-Item $part $dest -Force
                return $true
            } catch { Log ('download failed ' + $url + ' ' + $_.Exception.Message) }
        }
        Start-Sleep -Seconds 2
    }
    return $false
}

function Fail($what) {
    Log ('FAILED: ' + $what)
    Msg ('معرفتش أنزّل ' + $what + '. اتأكد إن النت شغال وجرّب تفتح البرنامج تاني. اللي اتنزّل قبل كده مش هيتنزّل تاني.') 'Error'
    $script:closing = $true
    $form.Close()
    exit
}

function Ask-Text($title, $prompt) {
    $f = New-Object System.Windows.Forms.Form
    $f.Text = $title
    $f.Size = New-Object System.Drawing.Size(520, 260)
    $f.StartPosition = 'CenterParent'
    $f.RightToLeft = [System.Windows.Forms.RightToLeft]::Yes
    $f.RightToLeftLayout = $true
    $f.Font = New-Object System.Drawing.Font('Segoe UI', 11)
    $f.FormBorderStyle = 'FixedDialog'
    $f.MaximizeBox = $false
    $f.MinimizeBox = $false
    $l = New-Object System.Windows.Forms.Label
    $l.Location = New-Object System.Drawing.Point(15, 12)
    $l.Size = New-Object System.Drawing.Size(480, 100)
    $l.Text = $prompt
    $f.Controls.Add($l)
    $t = New-Object System.Windows.Forms.TextBox
    $t.Location = New-Object System.Drawing.Point(15, 120)
    $t.Size = New-Object System.Drawing.Size(480, 28)
    $t.RightToLeft = [System.Windows.Forms.RightToLeft]::No
    $f.Controls.Add($t)
    $ok = New-Object System.Windows.Forms.Button
    $ok.Text = 'تمام'
    $ok.Location = New-Object System.Drawing.Point(15, 165)
    $ok.Size = New-Object System.Drawing.Size(480, 36)
    $ok.DialogResult = [System.Windows.Forms.DialogResult]::OK
    $f.Controls.Add($ok)
    $f.AcceptButton = $ok
    $res = $f.ShowDialog($form)
    if ($res -ne [System.Windows.Forms.DialogResult]::OK) { return $null }
    return $t.Text.Trim()
}

function Ensure-Token {
    $tp = Join-Path $Data 'token.txt'
    while (-not (Test-Path $tp)) {
        $t = Ask-Text 'التوكن' ('الصق توكن البوت هنا (مرة واحدة بس).' + "`r`n" + 'افتح @BotFather في تلجرام، انسخ التوكن اللي بعتهولك (شكله أرقام وبعدها : وبعدها حروف)، وبعدين اضغط Ctrl+V في الخانة اللي تحت.')
        if (-not $t) { Msg 'من غير التوكن البوت مش هيشتغل. افتح البرنامج تاني وقت ما تكون جاهز.'; $script:closing = $true; $form.Close(); exit }
        Set-Status 'بتأكد من التوكن...' '' -1
        try {
            $r = Invoke-RestMethod -Uri ('https://api.telegram.org/bot' + $t + '/getMe') -TimeoutSec 30
            if ($r.ok) {
                [System.IO.File]::WriteAllText($tp, $t, (New-Object System.Text.UTF8Encoding($false)))
                Log ('token ok for @' + $r.result.username)
            }
        } catch {
            Log ('token check failed: ' + $_.Exception.Message)
            Msg 'التوكن ده مش مقبول (غلط أو ناقص) أو مفيش نت. انسخه تاني من BotFather بالكامل وجرّب.' 'Warning'
        }
    }
}

function Ensure-Owner {
    $op = Join-Path $Data 'owner_id.txt'
    while (-not (Test-Path $op)) {
        $t = Ask-Text 'رقم حسابك' ('اكتب رقم حسابك على تلجرام (أرقام بس). ده اللي بيخلي البوت ليك إنت بس.' + "`r`n" + 'افتح تلجرام وادخل على @userinfobot واضغط Start، هيرد عليك برقم اسمه Id. اكتبه هنا.')
        if (-not $t) { Msg 'من غير رقم الحساب البوت مش هيشتغل. افتح البرنامج تاني وقت ما تكون جاهز.'; $script:closing = $true; $form.Close(); exit }
        if ($t -match '^\d{5,15}$') {
            [System.IO.File]::WriteAllText($op, $t, (New-Object System.Text.UTF8Encoding($false)))
            Log 'owner id saved'
        } else {
            Msg 'الرقم ده مش مظبوط. لازم أرقام بس (من 5 لـ 15 رقم) زي اللي @userinfobot بعتهولك.' 'Warning'
        }
    }
}

function Start-Bot {
    $pw = Join-Path $Py 'pythonw.exe'
    $script:proc = Start-Process -FilePath $pw -ArgumentList @("`"$(Join-Path $Root 'bot.py')`"") -WorkingDirectory $Root -WindowStyle Hidden -PassThru
    Log ('bot started pid ' + $script:proc.Id)
}

try {
    $form.Show()
    Set-Status 'بنجهّز البرنامج...' 'أول مرة بس هيتنزّل كام ملف (حوالي 150 ميجا). سيب الشباك مفتوح.' -1

    # 1) portable Python (no install needed)
    if (-not (Test-Path (Join-Path $Py 'pythonw.exe'))) {
        $zip = Join-Path $Root 'python.zip'
        if (-not (Get-File 'https://www.python.org/ftp/python/3.12.8/python-3.12.8-embed-amd64.zip' $zip 'الخطوة 1 من 3: بنحمّل بايثون (نسخة صغيرة)' 11094114)) { Fail 'بايثون' }
        Set-Status 'بنفك الضغط...' '' -1
        Expand-Archive -Path $zip -DestinationPath $Py -Force
        Remove-Item $zip -Force
    }
    # 2) yt-dlp
    if (-not (Test-Path (Join-Path $Tools 'yt-dlp.exe'))) {
        if (-not (Get-File 'https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe' (Join-Path $Tools 'yt-dlp.exe') 'الخطوة 2 من 3: بنحمّل أداة التحميل (yt-dlp)' 23627865)) { Fail 'أداة التحميل' }
    }
    # 3) ffmpeg
    if (-not (Test-Path (Join-Path $Tools 'ffmpeg.exe'))) {
        $zip = Join-Path $Root 'ffmpeg.zip'
        $got = Get-File 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip' $zip 'الخطوة 3 من 3: بنحمّل ffmpeg (أكبر ملف، ممكن ياخد كام دقيقة)' 119467219
        if (-not $got) { $got = Get-File 'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip' $zip 'الخطوة 3 من 3: بنحمّل ffmpeg (رابط تاني)' 206043773 }
        if (-not $got) { Fail 'ffmpeg' }
        Set-Status 'بنفك ضغط ffmpeg... (ثواني)' '' -1
        $za = [System.IO.Compression.ZipFile]::OpenRead($zip)
        try {
            foreach ($e in $za.Entries) {
                if ($e.FullName -match '(^|/)bin/(ffmpeg|ffprobe)\.exe$') {
                    [System.IO.Compression.ZipFileExtensions]::ExtractToFile($e, (Join-Path $Tools $e.Name), $true)
                }
            }
        } finally { $za.Dispose() }
        Remove-Item $zip -Force
        if (-not (Test-Path (Join-Path $Tools 'ffmpeg.exe'))) { Fail 'ffmpeg (الملف ناقص)' }
    }

    Ensure-Token
    Ensure-Owner

    $bar.Style = 'Marquee'
    Start-Bot
    Set-Status 'البوت شغّال ✅' 'افتح تلجرام على موبايلك وابعتله /start، وبعدين أي لينك فيديو. سيب الشباك ده مفتوح (صغّره بس) والنت شغال والجهاز صاحي. لو قفلته البوت بيقف.' -1
    $form.WindowState = 'Minimized'

    while (-not $script:closing) {
        [System.Windows.Forms.Application]::DoEvents()
        Start-Sleep -Milliseconds 300
        if ($script:proc -and $script:proc.HasExited) {
            $code = $script:proc.ExitCode
            Log ('bot exited code ' + $code)
            if ($code -eq 3) { Msg 'فيه نسخة تانية من البوت شغالة بالفعل.' 'Warning'; break }
            if ($code -eq 5) {
                Remove-Item (Join-Path $Data 'owner_id.txt') -Force -ErrorAction SilentlyContinue
                Ensure-Owner
            } elseif ($code -eq 4) {
                Remove-Item (Join-Path $Data 'token.txt') -Force -ErrorAction SilentlyContinue
                $form.WindowState = 'Normal'
                Msg 'تلجرام رفض التوكن. هنطلب منك تلصقه تاني.' 'Warning'
                Ensure-Token
            } else {
                $form.WindowState = 'Normal'
                Set-Status 'البوت وقف فجأة، بيشغّله تاني...' '' -1
                for ($i = 0; $i -lt 10 -and -not $script:closing; $i++) { Start-Sleep -Milliseconds 500; [System.Windows.Forms.Application]::DoEvents() }
            }
            if (-not $script:closing) {
                Start-Bot
                Set-Status 'البوت شغّال ✅' 'افتح تلجرام على موبايلك وابعتله أي لينك فيديو. سيب الشباك ده مفتوح.' -1
                $form.WindowState = 'Minimized'
            }
        }
    }
} catch {
    Log ('launcher error: ' + $_.Exception.Message)
    Msg ('حصل خطأ: ' + $_.Exception.Message + "`r`nالتفاصيل في data\launcher.log") 'Error'
} finally {
    $script:closing = $true
    Stop-Bot
    try { $mutex.ReleaseMutex() } catch {}
}
