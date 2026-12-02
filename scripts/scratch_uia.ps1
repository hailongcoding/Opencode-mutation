# Throwaway WinForms window used by selftest.py.
# It exposes stable, English-named UI Automation controls (AutomationId = Name)
# so the self-test never depends on localized system dialogs such as Run.
param(
    [string]$Title = "Computer-use UIA selftest",
    [string]$StateFile = ""
)

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

function Set-State {
    param([string]$Text)
    if ($StateFile) {
        try {
            [IO.File]::WriteAllText($StateFile, $Text)
        } catch { }
    }
}

[Windows.Forms.Application]::EnableVisualStyles()

$form = New-Object Windows.Forms.Form
$form.Text = $Title
$form.Name = "TestForm"
$form.ClientSize = New-Object Drawing.Size(900, 620)
$form.StartPosition = "Manual"
$form.Location = New-Object Drawing.Point(80, 80)
$form.TopMost = $true

$menu = New-Object Windows.Forms.MenuStrip
$menu.Name = "TestMenu"
$fileMenu = New-Object Windows.Forms.ToolStripMenuItem("File")
$fileMenu.Name = "FileMenu"
$testAction = New-Object Windows.Forms.ToolStripMenuItem("Test Action")
$testAction.Name = "TestAction"
$testAction.Add_Click({ Set-State "menu-clicked" })
$subMenu = New-Object Windows.Forms.ToolStripMenuItem("Test Submenu")
$subMenu.Name = "TestSubmenu"
$deepAction = New-Object Windows.Forms.ToolStripMenuItem("Deep Action")
$deepAction.Name = "DeepAction"
$deepAction.Add_Click({ Set-State "deep-menu-clicked" })
[void]$subMenu.DropDownItems.Add($deepAction)
[void]$fileMenu.DropDownItems.Add($testAction)
[void]$fileMenu.DropDownItems.Add($subMenu)
[void]$menu.Items.Add($fileMenu)
$form.MainMenuStrip = $menu
$form.Controls.Add($menu)

$label = New-Object Windows.Forms.Label
$label.Name = "StatusLabel"
$label.Text = "Ready"
$label.AutoSize = $true
$label.Location = New-Object Drawing.Point(20, 42)
$form.Controls.Add($label)

$field = New-Object Windows.Forms.TextBox
$field.Name = "TestField"
$field.Text = "initial"
$field.Location = New-Object Drawing.Point(20, 70)
$field.Width = 220
$form.Controls.Add($field)

$button = New-Object Windows.Forms.Button
$button.Name = "TestButton"
$button.Text = "Test Button"
$button.Location = New-Object Drawing.Point(270, 68)
$button.Width = 110
$button.Add_Click({
    $label.Text = "Clicked"
    Set-State "button-clicked"
})
$form.Controls.Add($button)

$check = New-Object Windows.Forms.CheckBox
$check.Name = "TestCheck"
$check.Text = "Test Check"
$check.AutoSize = $true
$check.Location = New-Object Drawing.Point(20, 108)
$check.Add_CheckedChanged({ Set-State ("check:" + $check.Checked) })
$form.Controls.Add($check)

$combo = New-Object Windows.Forms.ComboBox
$combo.Name = "TestCombo"
$combo.DropDownStyle = [Windows.Forms.ComboBoxStyle]::DropDownList
$combo.Location = New-Object Drawing.Point(20, 140)
$combo.Width = 220
[void]$combo.Items.AddRange(@("Alpha", "Beta", "Gamma"))
$combo.SelectedIndex = 0
$combo.Add_SelectedIndexChanged({ Set-State ("combo:" + $combo.SelectedItem) })
$form.Controls.Add($combo)

$list = New-Object Windows.Forms.ListBox
$list.Name = "TestList"
$list.Location = New-Object Drawing.Point(20, 180)
$list.Size = New-Object Drawing.Size(240, 260)
[void]$list.Items.AddRange(@("Row One", "Row Two", "Row Three"))
for ($index = 1; $index -le 60; $index++) {
    [void]$list.Items.Add("Item $index")
}
$form.Controls.Add($list)

$grid = New-Object Windows.Forms.DataGridView
$grid.Name = "TestGrid"
$grid.Location = New-Object Drawing.Point(400, 68)
$grid.Size = New-Object Drawing.Size(350, 260)
$grid.AllowUserToAddRows = $false
$grid.AllowUserToDeleteRows = $false
$grid.RowHeadersVisible = $false
$grid.ReadOnly = $true
$grid.AutoSizeColumnsMode = [Windows.Forms.DataGridViewAutoSizeColumnsMode]::Fill
$colName = New-Object Windows.Forms.DataGridViewTextBoxColumn
$colName.Name = "Name"
$colName.HeaderText = "Name"
$colValue = New-Object Windows.Forms.DataGridViewTextBoxColumn
$colValue.Name = "Value"
$colValue.HeaderText = "Value"
[void]$grid.Columns.Add($colName)
[void]$grid.Columns.Add($colValue)
[void]$grid.Rows.Add("Alpha", "1")
[void]$grid.Rows.Add("Beta", "2")
[void]$grid.Rows.Add("Gamma", "3")
$form.Controls.Add($grid)

$hide = New-Object Windows.Forms.Button
$hide.Name = "HideMe"
$hide.Text = "Hide Me"
$hide.Location = New-Object Drawing.Point(270, 108)
$hide.Width = 110
$hide.Add_Click({
    $hide.Visible = $false
    Set-State "hidden"
})
$form.Controls.Add($hide)

$openButton = New-Object Windows.Forms.Button
$openButton.Name = "OpenDialog"
$openButton.Text = "Open Dialog"
$openButton.Location = New-Object Drawing.Point(270, 140)
$openButton.Width = 110
$openButton.Add_Click({
    $dialog = New-Object Windows.Forms.OpenFileDialog
    $dialog.Title = "Computer-use file dialog"
    $dialog.CheckFileExists = $false
    $dialog.CheckPathExists = $false
    $dialog.InitialDirectory = [IO.Path]::GetTempPath()
    if ($dialog.ShowDialog($form) -eq [Windows.Forms.DialogResult]::OK) {
        Set-State ("file:" + $dialog.FileName)
    }
})
$form.Controls.Add($openButton)

$saveButton = New-Object Windows.Forms.Button
$saveButton.Name = "SaveDialog"
$saveButton.Text = "Save Dialog"
$saveButton.Location = New-Object Drawing.Point(270, 350)
$saveButton.Width = 110
$saveButton.Add_Click({
    $dialog = New-Object Windows.Forms.SaveFileDialog
    $dialog.Title = "Computer-use save dialog"
    $dialog.CheckFileExists = $false
    $dialog.CheckPathExists = $false
    $dialog.InitialDirectory = [IO.Path]::GetTempPath()
    $dialog.FileName = "selftest-save.txt"
    if ($dialog.ShowDialog($form) -eq [Windows.Forms.DialogResult]::OK) {
        Set-State ("save:" + $dialog.FileName)
    }
})
$form.Controls.Add($saveButton)

$folderButton = New-Object Windows.Forms.Button
$folderButton.Name = "FolderDialog"
$folderButton.Text = "Folder Dialog"
$folderButton.Location = New-Object Drawing.Point(270, 385)
$folderButton.Width = 110
$folderButton.Add_Click({
    $dialog = New-Object Windows.Forms.FolderBrowserDialog
    $dialog.Description = "Computer-use folder dialog"
    $dialog.SelectedPath = [IO.Path]::GetTempPath()
    if ($dialog.ShowDialog($form) -eq [Windows.Forms.DialogResult]::OK) {
        Set-State ("folder:" + $dialog.SelectedPath)
    }
})
$form.Controls.Add($folderButton)

$disabled = New-Object Windows.Forms.Button
$disabled.Name = "DisabledButton"
$disabled.Text = "Disabled"
$disabled.Location = New-Object Drawing.Point(270, 420)
$disabled.Width = 110
$disabled.Enabled = $false
$form.Controls.Add($disabled)

$tree = New-Object Windows.Forms.TreeView
$tree.Name = "TestTree"
$tree.Location = New-Object Drawing.Point(270, 180)
$tree.Size = New-Object Drawing.Size(120, 160)
$root = $tree.Nodes.Add("Root")
[void]$root.Nodes.Add("Child One")
[void]$root.Nodes.Add("Child Two")
$tree.Add_AfterSelect({ Set-State ("tree:" + $tree.SelectedNode.Text) })
$tree.Add_AfterExpand({ Set-State ("expanded:" + $tree.SelectedNode.Text) })
$form.Controls.Add($tree)

$hpanel = New-Object Windows.Forms.Panel
$hpanel.Name = "TestHScroll"
$hpanel.Location = New-Object Drawing.Point(400, 370)
$hpanel.Size = New-Object Drawing.Size(350, 100)
$hpanel.AutoScroll = $true
$wide = New-Object Windows.Forms.Label
$wide.Name = "WideLabel"
$wide.Text = "wide content " * 30
$wide.AutoSize = $true
$wide.Location = New-Object Drawing.Point(0, 0)
$hpanel.Controls.Add($wide)
$form.Controls.Add($hpanel)

$tabs = New-Object Windows.Forms.TabControl
$tabs.Name = "TestTabs"
$tabs.Location = New-Object Drawing.Point(20, 455)
$tabs.Size = New-Object Drawing.Size(350, 120)
$tabOne = New-Object Windows.Forms.TabPage
$tabOne.Name = "TabOne"
$tabOne.Text = "Tab One"
$tabOneLabel = New-Object Windows.Forms.Label
$tabOneLabel.Text = "First tab"
$tabOneLabel.AutoSize = $true
$tabOneLabel.Location = New-Object Drawing.Point(10, 10)
$tabOne.Controls.Add($tabOneLabel)
$tabTwo = New-Object Windows.Forms.TabPage
$tabTwo.Name = "TabTwo"
$tabTwo.Text = "Tab Two"
$tabTwoLabel = New-Object Windows.Forms.Label
$tabTwoLabel.Text = "Second tab"
$tabTwoLabel.AutoSize = $true
$tabTwoLabel.Location = New-Object Drawing.Point(10, 10)
$tabTwo.Controls.Add($tabTwoLabel)
[void]$tabs.TabPages.Add($tabOne)
[void]$tabs.TabPages.Add($tabTwo)
$tabs.Add_SelectedIndexChanged({ Set-State ("tab:" + $tabs.SelectedTab.Text) })
$form.Controls.Add($tabs)

$context = New-Object Windows.Forms.ContextMenuStrip
$context.Name = "TestContext"
$contextOne = New-Object Windows.Forms.ToolStripMenuItem("Context One")
$contextOne.Name = "ContextOne"
$contextOne.Add_Click({ Set-State "context-one" })
$contextTwo = New-Object Windows.Forms.ToolStripMenuItem("Context Two")
$contextTwo.Name = "ContextTwo"
$contextTwo.Add_Click({ Set-State "context-two" })
[void]$context.Items.Add($contextOne)
[void]$context.Items.Add($contextTwo)
$list.ContextMenuStrip = $context

$ticker = New-Object Windows.Forms.Label
$ticker.Name = "TickerLabel"
$ticker.Text = "tick 0"
$ticker.AutoSize = $true
$ticker.Location = New-Object Drawing.Point(400, 480)
$form.Controls.Add($ticker)

$script:ticks = 0
$timer = New-Object Windows.Forms.Timer
$timer.Interval = 450
$timer.Add_Tick({
    $script:ticks++
    if (($script:ticks % 2) -eq 0) {
        $ticker.Text = "tick even"
    } else {
        $ticker.Text = "tick odd"
    }
})
$timer.Start()

$stopButton = New-Object Windows.Forms.Button
$stopButton.Name = "StopTicker"
$stopButton.Text = "Stop Ticker"
$stopButton.Location = New-Object Drawing.Point(760, 370)
$stopButton.Width = 110
$stopButton.Add_Click({
    $timer.Stop()
    Set-State "ticker-stopped"
})
$form.Controls.Add($stopButton)

# Scrollable discovery target for the explore tool: the first three controls
# are visible, while Next/Finish/Submit sit below the panel's fold. Submit is
# disabled so the report has to expose state without guessing intent.
$explorePanel = New-Object Windows.Forms.Panel
$explorePanel.Name = "ExplorePanel"
$explorePanel.Location = New-Object Drawing.Point(620, 470)
$explorePanel.Size = New-Object Drawing.Size(250, 140)
$explorePanel.AutoScroll = $true
$explorePanel.BorderStyle = [Windows.Forms.BorderStyle]::FixedSingle
$form.Controls.Add($explorePanel)

$exploreQuestion = New-Object Windows.Forms.Label
$exploreQuestion.Name = "ExploreQuestion"
$exploreQuestion.Text = "Question: Which planet has the most moons?"
$exploreQuestion.AutoSize = $true
$exploreQuestion.Location = New-Object Drawing.Point(5, 5)
$explorePanel.Controls.Add($exploreQuestion)

$exploreSaturn = New-Object Windows.Forms.RadioButton
$exploreSaturn.Name = "ExploreSaturn"
$exploreSaturn.Text = "Saturn"
$exploreSaturn.AutoSize = $true
$exploreSaturn.Checked = $true
$exploreSaturn.Location = New-Object Drawing.Point(5, 30)
$explorePanel.Controls.Add($exploreSaturn)

$exploreJupiter = New-Object Windows.Forms.RadioButton
$exploreJupiter.Name = "ExploreJupiter"
$exploreJupiter.Text = "Jupiter"
$exploreJupiter.AutoSize = $true
$exploreJupiter.Location = New-Object Drawing.Point(5, 55)
$explorePanel.Controls.Add($exploreJupiter)

$exploreCheck = New-Object Windows.Forms.Button
$exploreCheck.Name = "ExploreCheck"
$exploreCheck.Text = "Check Answer"
$exploreCheck.Location = New-Object Drawing.Point(5, 90)
$exploreCheck.Width = 120
$exploreCheck.Add_Click({
    $exploreQuestion.Text = "Correct! Well done."
    Set-State "explore-check"
})
$explorePanel.Controls.Add($exploreCheck)

$exploreNext = New-Object Windows.Forms.Button
$exploreNext.Name = "ExploreNext"
$exploreNext.Text = "Next Step"
$exploreNext.Location = New-Object Drawing.Point(5, 300)
$exploreNext.Width = 120
$exploreNext.Add_Click({ Set-State "explore-next" })
$explorePanel.Controls.Add($exploreNext)

$exploreFinish = New-Object Windows.Forms.Button
$exploreFinish.Name = "ExploreFinish"
$exploreFinish.Text = "Finish"
$exploreFinish.Location = New-Object Drawing.Point(5, 350)
$exploreFinish.Width = 120
$exploreFinish.Add_Click({ Set-State "explore-finish" })
$explorePanel.Controls.Add($exploreFinish)

$exploreSubmit = New-Object Windows.Forms.Button
$exploreSubmit.Name = "ExploreSubmit"
$exploreSubmit.Text = "Submit Answer"
$exploreSubmit.Location = New-Object Drawing.Point(5, 400)
$exploreSubmit.Width = 120
$exploreSubmit.Enabled = $false
$explorePanel.Controls.Add($exploreSubmit)

# Lazily materialized row: it exists only while the panel is scrolled down, so
# the explore scan has to report content that is gone after restoring to top.
$exploreLazy = New-Object Windows.Forms.Button
$exploreLazy.Name = "ExploreLazy"
$exploreLazy.Text = "Lazy Extra"
$exploreLazy.Location = New-Object Drawing.Point(5, 450)
$exploreLazy.Width = 120
$exploreLazy.Add_Click({ Set-State "explore-lazy" })

$explorePanel.Add_Scroll({
    $offset = $explorePanel.VerticalScroll.Value
    if ($offset -gt 200 -and -not $explorePanel.Controls.Contains($exploreLazy)) {
        $explorePanel.Controls.Add($exploreLazy)
    } elseif ($offset -le 10 -and $explorePanel.Controls.Contains($exploreLazy)) {
        $explorePanel.Controls.Remove($exploreLazy)
    }
})

[void]$form.ShowDialog()
