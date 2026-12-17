Add-Type -AssemblyName PresentationFramework
Add-Type -AssemblyName PresentationCore
Add-Type -AssemblyName WindowsBase

$ErrorActionPreference = 'Stop'

function Invoke-AgxCli {
    param(
        [string[]]$CliArgs,
        [string]$StdinText = ''
    )
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $bridgeExe = Join-Path $PSScriptRoot 'agx-bridge.exe'
    if (-not (Test-Path $bridgeExe)) { $bridgeExe = Join-Path $env:USERPROFILE '.config\agx\agx-bridge.exe' }
    $psi.FileName = $bridgeExe
    $escaped = $CliArgs | ForEach-Object {
        if ($_ -match '\s|"') { '"' + ($_ -replace '"', '\"') + '"' } else { $_ }
    }
    $psi.Arguments = 'cli ' + ($escaped -join ' ')
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8

    $proc = [System.Diagnostics.Process]::Start($psi)
    if ($StdinText.Length -gt 0) {
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        $sw = New-Object System.IO.StreamWriter($proc.StandardInput.BaseStream, $utf8NoBom)
        $sw.Write($StdinText)
        $sw.Flush()
        $sw.Close()
    } else {
        $proc.StandardInput.Close()
    }
    $stdout = $proc.StandardOutput.ReadToEnd()
    $stderr = $proc.StandardError.ReadToEnd()
    $proc.WaitForExit(50000) | Out-Null
    if (-not $proc.HasExited) {
        try { $proc.Kill() } catch {}
        return [pscustomobject]@{ ok = $false; error = 'Timed out waiting for WSL agx-pool-mcp.' }
    }
    $trimmed = $stdout.Trim()
    if ($trimmed.StartsWith('{')) {
        try { return ($trimmed | ConvertFrom-Json) } catch {}
    }
    $msg = if ($stderr.Trim()) { $stderr.Trim() } else { "Exit code $($proc.ExitCode)" }
    return [pscustomobject]@{ ok = $false; error = $msg }
}

[xml]$xaml = @'
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        Title="AGX Accounts — Failover Pool"
        Width="780" Height="560" MinWidth="680" MinHeight="480"
        WindowStartupLocation="CenterScreen"
        Background="#F7F8FA" FontFamily="Segoe UI" FontSize="13">
  <Window.Resources>
    <Style TargetType="Button">
      <Setter Property="Padding" Value="12,6"/>
      <Setter Property="Background" Value="#FFFFFF"/>
      <Setter Property="Foreground" Value="#18181B"/>
      <Setter Property="BorderBrush" Value="#D4D4D8"/>
      <Setter Property="BorderThickness" Value="1"/>
      <Setter Property="Cursor" Value="Hand"/>
      <Setter Property="Template">
        <Setter.Value>
          <ControlTemplate TargetType="Button">
            <Border x:Name="bd" Background="{TemplateBinding Background}"
                    BorderBrush="{TemplateBinding BorderBrush}"
                    BorderThickness="{TemplateBinding BorderThickness}"
                    CornerRadius="6" Padding="{TemplateBinding Padding}">
              <ContentPresenter HorizontalAlignment="Center" VerticalAlignment="Center"/>
            </Border>
            <ControlTemplate.Triggers>
              <Trigger Property="IsMouseOver" Value="True">
                <Setter TargetName="bd" Property="Background" Value="#F4F4F5"/>
              </Trigger>
              <Trigger Property="IsEnabled" Value="False">
                <Setter TargetName="bd" Property="Opacity" Value="0.5"/>
              </Trigger>
            </ControlTemplate.Triggers>
          </ControlTemplate>
        </Setter.Value>
      </Setter>
    </Style>
    <Style x:Key="PrimaryBtn" TargetType="Button" BasedOn="{StaticResource {x:Type Button}}">
      <Setter Property="Background" Value="#18181B"/>
      <Setter Property="Foreground" Value="#FFFFFF"/>
      <Setter Property="BorderBrush" Value="#18181B"/>
      <Setter Property="FontWeight" Value="SemiBold"/>
      <Setter Property="Template">
        <Setter.Value>
          <ControlTemplate TargetType="Button">
            <Border x:Name="bd" Background="{TemplateBinding Background}"
                    BorderBrush="{TemplateBinding BorderBrush}"
                    BorderThickness="{TemplateBinding BorderThickness}"
                    CornerRadius="6" Padding="{TemplateBinding Padding}">
              <ContentPresenter HorizontalAlignment="Center" VerticalAlignment="Center"/>
            </Border>
            <ControlTemplate.Triggers>
              <Trigger Property="IsMouseOver" Value="True">
                <Setter TargetName="bd" Property="Background" Value="#27272A"/>
              </Trigger>
              <Trigger Property="IsEnabled" Value="False">
                <Setter TargetName="bd" Property="Opacity" Value="0.5"/>
              </Trigger>
            </ControlTemplate.Triggers>
          </ControlTemplate>
        </Setter.Value>
      </Setter>
    </Style>
    <Style x:Key="DangerBtn" TargetType="Button" BasedOn="{StaticResource {x:Type Button}}">
      <Setter Property="Foreground" Value="#B91C1C"/>
      <Setter Property="BorderBrush" Value="#FECACA"/>
    </Style>
  </Window.Resources>

  <Grid Margin="16">
    <Grid.RowDefinitions>
      <RowDefinition Height="Auto"/>
      <RowDefinition Height="*"/>
      <RowDefinition Height="Auto"/>
      <RowDefinition Height="Auto"/>
      <RowDefinition Height="Auto"/>
    </Grid.RowDefinitions>

    <!-- Header -->
    <DockPanel Grid.Row="0" Margin="0,0,0,12">
      <StackPanel Orientation="Horizontal" DockPanel.Dock="Right" VerticalAlignment="Center">
        <Button x:Name="BtnRefresh" Content="Refresh" Margin="0,0,8,0"/>
        <Button x:Name="BtnVerify" Content="Verify All Live"/>
      </StackPanel>
      <StackPanel>
        <TextBlock Text="AGX Accounts" FontSize="19" FontWeight="SemiBold" Foreground="#09090B"/>
        <TextBlock x:Name="TxtSummary" Text="Loading pool..." FontSize="12" Foreground="#52525B" Margin="0,2,0,0"/>
      </StackPanel>
    </DockPanel>

    <!-- Accounts Table -->
    <Border Grid.Row="1" Background="#FFFFFF" BorderBrush="#E4E4E7" BorderThickness="1" CornerRadius="8" Padding="1">
      <DataGrid x:Name="GridAccounts" AutoGenerateColumns="False" IsReadOnly="True"
                SelectionMode="Single" HeadersVisibility="Column" GridLinesVisibility="Horizontal"
                HorizontalGridLinesBrush="#F4F4F5" RowHeight="30" BorderThickness="0"
                Background="#FFFFFF" CanUserResizeRows="False" CanUserAddRows="False">
        <DataGrid.Columns>
          <DataGridTextColumn Header="" Binding="{Binding ActiveMark}" Width="28"/>
          <DataGridTextColumn Header="ID" Binding="{Binding Id}" Width="56"/>
          <DataGridTextColumn Header="Label" Binding="{Binding Label}" Width="82"/>
          <DataGridTextColumn Header="Account" Binding="{Binding Email}" Width="145"/>
          <DataGridTextColumn Header="Slot" Binding="{Binding Slot}" Width="48"/>
          <DataGridTextColumn Header="Tier" Binding="{Binding Tier}" Width="56"/>
          <DataGridTextColumn Header="Models" Binding="{Binding Models}" Width="*"/>
          <DataGridTextColumn Header="Status" Binding="{Binding Status}" Width="96"/>
          <DataGridTextColumn Header="1h / 24h" Binding="{Binding Usage}" Width="68"/>
          <DataGridTextColumn Header="Hits" Binding="{Binding Hits}" Width="42"/>
        </DataGrid.Columns>
      </DataGrid>
    </Border>

    <!-- Table Actions -->
    <StackPanel Grid.Row="2" Orientation="Horizontal" Margin="0,8,0,14">
      <Button x:Name="BtnSetActive" Content="Set Active" Margin="0,0,8,0"/>
      <Button x:Name="BtnResetCd" Content="Clear Cooldown" Margin="0,0,8,0"/>
      <Button x:Name="BtnRemove" Content="Remove Selected" Style="{StaticResource DangerBtn}"/>
    </StackPanel>

    <!-- Add Account Box -->
    <Border Grid.Row="3" Background="#FFFFFF" BorderBrush="#E4E4E7" BorderThickness="1" CornerRadius="8" Padding="12">
      <StackPanel>
        <DockPanel Margin="0,0,0,8">
          <StackPanel Orientation="Horizontal" DockPanel.Dock="Right" VerticalAlignment="Center">
            <TextBlock Text="Label:" VerticalAlignment="Center" Foreground="#52525B" Margin="0,0,6,0"/>
            <TextBox x:Name="TxtLabel" Width="120" Padding="6,4" BorderBrush="#D4D4D8" Margin="0,0,8,0"/>
            <Button x:Name="BtnImportClip" Content="Import from Clipboard" Style="{StaticResource PrimaryBtn}"/>
          </StackPanel>
          <TextBlock Text="Add Account (paste Copy as cURL from gemini.google.com)" FontWeight="SemiBold" VerticalAlignment="Center" Foreground="#18181B"/>
        </DockPanel>
        <TextBox x:Name="TxtCurl" Height="88" AcceptsReturn="True" TextWrapping="Wrap"
                 VerticalScrollBarVisibility="Auto" FontFamily="Consolas" FontSize="11.5"
                 Padding="8,6" BorderBrush="#D4D4D8" Background="#FAFAFA"/>
        <DockPanel Margin="0,8,0,0">
          <StackPanel Orientation="Horizontal" DockPanel.Dock="Right">
            <Button x:Name="BtnClear" Content="Clear" Margin="0,0,8,0"/>
            <Button x:Name="BtnAddPasted" Content="Add Pasted cURL" Style="{StaticResource PrimaryBtn}"/>
          </StackPanel>
          <TextBlock Text="Chrome: gemini.google.com -> F12 -> Network -> right-click request -> Copy as cURL (bash)"
                     FontSize="11.5" Foreground="#71717A" VerticalAlignment="Center"/>
        </DockPanel>
      </StackPanel>
    </Border>

    <!-- Status Bar -->
    <TextBlock x:Name="TxtStatus" Grid.Row="4" Margin="2,10,2,0" FontSize="12" Foreground="#3F3F46" TextWrapping="Wrap"
               Text="Ready. Quota note: Gemini Web has no remaining-prompt count API; pool auto-fails over on 429/RESOURCE_EXHAUSTED."/>
  </Grid>
</Window>
'@

$reader = New-Object System.Xml.XmlNodeReader $xaml
$win = [Windows.Markup.XamlReader]::Load($reader)

$grid = $win.FindName('GridAccounts')
$txtSummary = $win.FindName('TxtSummary')
$txtStatus = $win.FindName('TxtStatus')
$txtLabel = $win.FindName('TxtLabel')
$txtCurl = $win.FindName('TxtCurl')
$btnRefresh = $win.FindName('BtnRefresh')
$btnVerify = $win.FindName('BtnVerify')
$btnSetActive = $win.FindName('BtnSetActive')
$btnResetCd = $win.FindName('BtnResetCd')
$btnRemove = $win.FindName('BtnRemove')
$btnImportClip = $win.FindName('BtnImportClip')
$btnAddPasted = $win.FindName('BtnAddPasted')
$btnClear = $win.FindName('BtnClear')

function Set-Busy([bool]$busy, [string]$msg = '') {
    foreach ($b in @($btnRefresh, $btnVerify, $btnSetActive, $btnResetCd, $btnRemove, $btnImportClip, $btnAddPasted)) {
        $b.IsEnabled = (-not $busy)
    }
    if ($msg) { $txtStatus.Text = $msg; $txtStatus.Foreground = '#3F3F46' }
    $win.Dispatcher.Invoke([action]{}, [Windows.Threading.DispatcherPriority]::Background)
}

function Set-Feedback([string]$msg, [bool]$isError = $false) {
    $txtStatus.Text = $msg
    $txtStatus.Foreground = if ($isError) { '#B91C1C' } else { '#15803D' }
}

function Refresh-Pool([bool]$verify = $false) {
    $label = if ($verify) { 'Syncing all accounts with Google...' } else { 'Refreshing pool...' }
    Set-Busy $true $label
    $args = if ($verify) { @('status', '--verify') } else { @('status') }
    $res = Invoke-AgxCli -CliArgs $args
    Set-Busy $false
    if ($null -eq $res -or $null -eq $res.accounts) {
        $err = if ($res.error) { $res.error } else { 'Failed to load pool status.' }
        Set-Feedback $err $true
        return
    }
    $rows = @()
    foreach ($a in $res.accounts) {
        $st = $a.status
        if ($a.cooldown_remaining) { $st = "cd $($a.cooldown_remaining)" }
        $rows += [pscustomobject]@{
            ActiveMark = if ($a.active) { '*' } else { '' }
            Id         = $a.id
            Label      = $a.label
            Email      = $a.email_masked
            Slot       = "/u/$($a.authuser)"
            Tier       = $a.tier
            Models     = ($a.models -join ', ')
            Status     = $st
            Usage      = "$($a.requests_1h) / $($a.requests_24h)"
            Hits       = $a.quota_hits
        }
    }
    $grid.ItemsSource = $rows
    $activeDisp = if ($res.active_account) { $res.active_account } else { 'none' }
    $txtSummary.Text = "$($res.ready_accounts) / $($res.total_accounts) ready  |  Active: $activeDisp  |  Shared by Antigravity, OpenCode & Codex"
    if ($verify) {
        Set-Feedback "Verified $($res.total_accounts) account(s) live with Google." $false
    } else {
        $txtStatus.Text = 'Ready. Quota note: Gemini Web has no remaining-prompt API; pool auto-fails over on 429/RESOURCE_EXHAUSTED.'
        $txtStatus.Foreground = '#3F3F46'
    }
}

function Import-Raw([string]$raw) {
    if (-not $raw.Trim()) {
        Set-Feedback 'Nothing to import — paste a Copy as cURL (bash) from gemini.google.com first.' $true
        return
    }
    Set-Busy $true 'Importing & syncing with Gemini Web...'
    $cliArgs = @('add-stdin')
    $lbl = $txtLabel.Text.Trim()
    if ($lbl) { $cliArgs += @('--label', $lbl) }
    $res = Invoke-AgxCli -CliArgs $cliArgs -StdinText $raw
    Set-Busy $false
    if ($res.ok) {
        $txtCurl.Text = ''
        $txtLabel.Text = ''
        Refresh-Pool $false
        Set-Feedback "$($res.action.ToUpper()): $($res.account_id) ($($res.email_masked), /u/$($res.authuser), $($res.tier)) — $($res.total_accounts) account(s) in pool." $false
    } else {
        Set-Feedback ($res.error) $true
    }
}

$btnRefresh.Add_Click({ Refresh-Pool $false })
$btnVerify.Add_Click({ Refresh-Pool $true })
$btnClear.Add_Click({ $txtCurl.Text = ''; $txtLabel.Text = '' })
$btnAddPasted.Add_Click({ Import-Raw $txtCurl.Text })
$btnImportClip.Add_Click({
    $clip = ''
    try { $clip = [Windows.Clipboard]::GetText() } catch {}
    Import-Raw $clip
})

$btnSetActive.Add_Click({
    $sel = $grid.SelectedItem
    if (-not $sel) { Set-Feedback 'Select an account row first.' $true; return }
    Set-Busy $true "Switching active account to $($sel.Id)..."
    $res = Invoke-AgxCli -CliArgs @('switch', $sel.Id)
    Set-Busy $false
    if ($res.ok) { Refresh-Pool $false; Set-Feedback "Active account set to $($sel.Id) ($($res.email_masked))." $false }
    else { Set-Feedback $res.error $true }
})

$btnResetCd.Add_Click({
    $sel = $grid.SelectedItem
    if (-not $sel) { Set-Feedback 'Select an account row first.' $true; return }
    Set-Busy $true "Clearing cooldown on $($sel.Id)..."
    $res = Invoke-AgxCli -CliArgs @('switch', $sel.Id, '--reset')
    Set-Busy $false
    if ($res.ok) { Refresh-Pool $false; Set-Feedback "Cooldown cleared & active set to $($sel.Id)." $false }
    else { Set-Feedback $res.error $true }
})

$btnRemove.Add_Click({
    $sel = $grid.SelectedItem
    if (-not $sel) { Set-Feedback 'Select an account row first.' $true; return }
    $ans = [Windows.MessageBox]::Show("Remove $($sel.Id) ($($sel.Email)) from the agx pool?", 'Confirm Remove', 'YesNo', 'Warning')
    if ($ans -ne 'Yes') { return }
    Set-Busy $true "Removing $($sel.Id)..."
    $res = Invoke-AgxCli -CliArgs @('remove', $sel.Id)
    Set-Busy $false
    if ($res.ok) { Refresh-Pool $false; Set-Feedback "Removed $($sel.Id). Remaining: $($res.remaining_accounts)." $false }
    else { Set-Feedback $res.error $true }
})

$win.Add_ContentRendered({ Refresh-Pool $false })
$null = $win.ShowDialog()
