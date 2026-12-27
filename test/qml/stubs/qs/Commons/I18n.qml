pragma Singleton
import QtQuick

// Test stand-in for the shell's qs.Commons I18n: a key is its own text.
QtObject {
  function t(key) { return key }
  function tn(key, count) { return key + " %1" }
  function formatNumber(n) { return String(n) }
}
