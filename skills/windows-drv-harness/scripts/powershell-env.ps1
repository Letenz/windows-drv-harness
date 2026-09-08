# Windows PowerShell launched through a non-PowerShell agent may inherit a
# PowerShell 7 module path. Prefer its own built-in modules in that process.
if ($PSVersionTable.PSEdition -eq 'Desktop') {
  $builtInModules = Join-Path $PSHOME 'Modules'
  $modulePaths = @($builtInModules) + @($env:PSModulePath -split ';' | Where-Object { $_ -and $_ -ne $builtInModules })
  $env:PSModulePath = $modulePaths -join ';'
}
