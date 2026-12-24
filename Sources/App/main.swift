import AppKit

runUiSelfTests()

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.run()
