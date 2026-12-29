param(
    [string]$Path = ""
)

if (-not $Path) {
    throw "Pass -Path with the image file to inspect."
}
if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
    throw "Image file not found: $Path"
}

Add-Type -AssemblyName System.Runtime.WindowsRuntime

$asTaskGeneric = (
    [System.WindowsRuntimeSystemExtensions].GetMethods() |
    Where-Object {
        $_.Name -eq 'AsTask' -and
        $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    }
)[0]

function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}

[Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder,Windows.Foundation,ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime] | Out-Null

$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($Path)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if (-not $engine) {
    Write-Output "NO_OCR_ENGINE"
    exit 1
}

$result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
$scaleX = $decoder.PixelWidth / $bitmap.PixelWidth
$scaleY = $decoder.PixelHeight / $bitmap.PixelHeight
Write-Output "image=$($decoder.PixelWidth)x$($decoder.PixelHeight) bitmap=$($bitmap.PixelWidth)x$($bitmap.PixelHeight)"
foreach ($line in $result.Lines) {
    foreach ($word in $line.Words) {
        $r = $word.BoundingRect
        $x = [int]($r.X * $scaleX)
        $y = [int]($r.Y * $scaleY)
        $w = [int]($r.Width * $scaleX)
        $h = [int]($r.Height * $scaleY)
        Write-Output ("text={0} x={1} y={2} w={3} h={4}" -f $word.Text, $x, $y, $w, $h)
    }
}
