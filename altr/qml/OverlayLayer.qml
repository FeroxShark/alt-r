// Ventana capa (wlr-layer-shell) para Wayland/Hyprland: envuelve Overlay.qml sin duplicarlo.
// En Wayland una ventana común no elige su monitor ni su posición: aquí van por LayerShell.Window
// (márgenes respecto al área de trabajo del monitor elegido, ya que exclusionZone es 0).

import QtQuick
import QtQuick.Window
import org.kde.layershell 1.0 as LayerShell

Window {
    id: win
    title: "AltR overlay"
    visible: false
    color: "transparent"
    flags: Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus
    width: content.width
    height: content.height

    property int marginLeft: 0
    property int marginTop: 0
    property var targetScreen: null

    LayerShell.Window.scope: "altr-overlay"
    LayerShell.Window.layer: LayerShell.Window.LayerOverlay
    LayerShell.Window.anchors: LayerShell.Window.AnchorTop | LayerShell.Window.AnchorLeft
    LayerShell.Window.keyboardInteractivity: LayerShell.Window.KeyboardInteractivityNone
    LayerShell.Window.exclusionZone: 0
    LayerShell.Window.margins: ({ left: marginLeft, top: marginTop, right: 0, bottom: 0 })
    LayerShell.Window.screen: targetScreen
    LayerShell.Window.activateOnShow: false

    Overlay {
        id: content
        objectName: "overlay"
    }
}
