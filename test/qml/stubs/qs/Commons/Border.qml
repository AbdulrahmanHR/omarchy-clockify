pragma Singleton
import QtQuick

// Test stand-in for the shell's qs.Commons Border.
QtObject {
  function controlSpec(state, foreground, accent) { return { widths: { top: 1, right: 1, bottom: 1, left: 1 } } }
  function localOrSurfaceSpec(surface, key, color, fallback, width) { return controlSpec("normal", color, color) }
  function top(spec) { return spec.widths.top }
  function right(spec) { return spec.widths.right }
  function bottom(spec) { return spec.widths.bottom }
  function left(spec) { return spec.widths.left }
}
