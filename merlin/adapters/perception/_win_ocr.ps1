param(
    [Parameter(Mandatory = $true)][string]$ImagePath,
    [string]$LanguageTag = "",
    [int]$OffsetX = 0,
    [int]$OffsetY = 0
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName System.Runtime.WindowsRuntime
[void][Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
[void][Windows.Storage.FileAccessMode, Windows.Storage, ContentType = WindowsRuntime]
[void][Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType = WindowsRuntime]
[void][Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
[void][Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
[void][Windows.Graphics.Imaging.BitmapPixelFormat, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
[void][Windows.Graphics.Imaging.BitmapAlphaMode, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
[void][Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
[void][Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType = WindowsRuntime]
[void][Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and
    $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
}) | Select-Object -First 1
if ($null -eq $asTaskGeneric) {
    throw "Could not resolve System.WindowsRuntimeSystemExtensions.AsTask<IAsyncOperation<T>>"
}

function Await-WinRT {
    param($WinRtTask, [Type]$ResultType)
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}

$engine = $null
if ($LanguageTag) {
    $lang = New-Object Windows.Globalization.Language($LanguageTag)
    if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($lang)) {
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
    } else {
        @{ available = $false; reason = "OCR language not supported: $LanguageTag" } |
            ConvertTo-Json -Compress
        exit 0
    }
} else {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
}

if ($null -eq $engine) {
    @{ available = $false; reason = "No Windows.Media.Ocr language pack installed" } |
        ConvertTo-Json -Compress
    exit 0
}

$fullPath = (Resolve-Path -LiteralPath $ImagePath).Path
$stream = $null
$bitmap = $null
$converted = $null

try {
    $file = Await-WinRT ([Windows.Storage.StorageFile]::GetFileFromPathAsync($fullPath)) ([Windows.Storage.StorageFile])
    $stream = Await-WinRT ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = Await-WinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await-WinRT ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

    $ocrBitmap = $bitmap
    if ($bitmap.BitmapPixelFormat -ne [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8 -or
        $bitmap.BitmapAlphaMode -eq [Windows.Graphics.Imaging.BitmapAlphaMode]::Straight) {
        $converted = [Windows.Graphics.Imaging.SoftwareBitmap]::Convert(
            $bitmap,
            [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8,
            [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied
        )
        $ocrBitmap = $converted
    }

    $ocrResult = Await-WinRT ($engine.RecognizeAsync($ocrBitmap)) ([Windows.Media.Ocr.OcrResult])
    $linesOut = @()
    foreach ($line in $ocrResult.Lines) {
        $wordsOut = @()
        $minX = [double]::PositiveInfinity
        $minY = [double]::PositiveInfinity
        $maxX = [double]::NegativeInfinity
        $maxY = [double]::NegativeInfinity

        foreach ($w in $line.Words) {
            $r = $w.BoundingRect
            $wx1 = [int][Math]::Floor($r.X) + $OffsetX
            $wy1 = [int][Math]::Floor($r.Y) + $OffsetY
            $wx2 = [int][Math]::Ceiling($r.X + $r.Width) + $OffsetX
            $wy2 = [int][Math]::Ceiling($r.Y + $r.Height) + $OffsetY
            if ($wx1 -lt $minX) { $minX = $wx1 }
            if ($wy1 -lt $minY) { $minY = $wy1 }
            if ($wx2 -gt $maxX) { $maxX = $wx2 }
            if ($wy2 -gt $maxY) { $maxY = $wy2 }
            $wordsOut += @{
                text = [string]$w.Text
                bounds = @($wx1, $wy1, $wx2, $wy2)
            }
        }

        if ($wordsOut.Count -gt 0) {
            $linesOut += @{
                text = [string]$line.Text
                bounds = @([int]$minX, [int]$minY, [int]$maxX, [int]$maxY)
                words = $wordsOut
            }
        }
    }

    @{
        available = $true
        language = [string]$engine.RecognizerLanguage.LanguageTag
        text = [string]$ocrResult.Text
        lines = $linesOut
    } | ConvertTo-Json -Depth 6 -Compress
} finally {
    if ($null -ne $converted) { $converted.Dispose() }
    if ($null -ne $bitmap) { $bitmap.Dispose() }
    if ($null -ne $stream) { $stream.Dispose() }
}