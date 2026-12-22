#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WCHAT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SRC_REPO="${WECHATBRIDGE_SRC_DIR:-$WCHAT_ROOT/../mac-baseline/WeChatBridge-public/WeChatBridge}"
BUILD_ROOT="$WCHAT_ROOT/.build"
SRC_STAGE="$BUILD_ROOT/WeChatBridge-src"
OUT_BIN="$BUILD_ROOT/WeChatBridge"
SDK_PATH="${WECHATBRIDGE_SDKROOT:-/Library/Developer/CommandLineTools/SDKs/MacOSX26.5.sdk}"
MOD_CACHE="${CLANG_MODULE_CACHE_PATH:-/tmp/swift-modcache}"

if [ ! -d "$SRC_REPO" ]; then
  echo "ERROR: WeChatBridge source not found at $SRC_REPO" >&2
  exit 1
fi

if [ ! -d "$SDK_PATH" ]; then
  echo "ERROR: macOS SDK not found at $SDK_PATH (set WECHATBRIDGE_SDKROOT if installed elsewhere)" >&2
  exit 1
fi

rm -rf "$SRC_STAGE"
mkdir -p "$SRC_STAGE" "$MOD_CACHE"
cp "$SRC_REPO"/*.swift "$SRC_STAGE/"

python3 - "$SRC_STAGE/WeChatBridge.swift" <<'PY'
import sys
from pathlib import Path

path = Path(sys.argv[1])
src = path.read_text(encoding="utf-8")

# 1. Add expectedWindowTitle to SendRequest
old_req = """private struct SendRequest {
    var target: String = ""
    var text: String = ""
    var deliveryType: String?
    var voiceProfile: String?
    var audioPath: String?"""

new_req = """private struct SendRequest {
    var target: String = ""
    var text: String = ""
    var expectedWindowTitle: String?
    var deliveryType: String?
    var voiceProfile: String?
    var audioPath: String?"""

assert old_req in src, "SendRequest block not found"
src = src.replace(old_req, new_req, 1)

# 2. Add GET /health endpoint before SendRequest parsing
old_route = """            let method = String(parts[0]).uppercased()
            let pathAndQuery = String(parts[1])

            var sendRequest = SendRequest()"""

new_route = """            let method = String(parts[0]).uppercased()
            let pathAndQuery = String(parts[1])

            if method == "GET", (pathAndQuery == "/health" || pathAndQuery == "/v1/health") {
                self.respond(connection: connection, statusCode: 200, body: "OK: HEALTH")
                return
            }

            var sendRequest = SendRequest()"""

assert old_route in src, "route block not found"
src = src.replace(old_route, new_route, 1)

# 3. Pass expectedWindowTitle to sendViaUISearch
old_call = """            } else {
                result = self.runUIExclusive(tag: "SEND_\\(sendRequest.target)") {
                    self.sendViaUISearch(target: sendRequest.target, text: sendRequest.text, filePath: filePath)
                }
            }"""

new_call = """            } else {
                result = self.runUIExclusive(tag: "SEND_\\(sendRequest.target)") {
                    self.sendViaUISearch(
                        target: sendRequest.target,
                        text: sendRequest.text,
                        filePath: filePath,
                        expectedWindowTitle: sendRequest.expectedWindowTitle
                    )
                }
            }"""

assert old_call in src, "sendViaUISearch call site not found"
src = src.replace(old_call, new_call, 1)

# 4. Parse expectedWindowTitle in sendRequestFromJSON & sendRequestFromQueryItems
old_json = """        return SendRequest(
            target: String(describing: obj["target"] ?? "").trimmingCharacters(in: .whitespacesAndNewlines),
            text: String(describing: obj["text"] ?? "").trimmingCharacters(in: .whitespacesAndNewlines),
            deliveryType: deliveryType,
            voiceProfile: voiceProfile,
            audioPath: String(describing: obj["path"] ?? obj["audioPath"] ?? obj["audio_path"] ?? "").trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty
        )"""

new_json = """        let expectedTitle = (obj["expectedWindowTitle"] as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty
        return SendRequest(
            target: String(describing: obj["target"] ?? "").trimmingCharacters(in: .whitespacesAndNewlines),
            text: String(describing: obj["text"] ?? "").trimmingCharacters(in: .whitespacesAndNewlines),
            expectedWindowTitle: expectedTitle,
            deliveryType: deliveryType,
            voiceProfile: voiceProfile,
            audioPath: String(describing: obj["path"] ?? obj["audioPath"] ?? obj["audio_path"] ?? "").trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty
        )"""

assert old_json in src, "sendRequestFromJSON block not found"
src = src.replace(old_json, new_json, 1)

old_q = """        return SendRequest(
            target: value("target")?.trimmingCharacters(in: .whitespacesAndNewlines) ?? "",
            text: value("text")?.trimmingCharacters(in: .whitespacesAndNewlines) ?? "",
            deliveryType: (value("delivery.type") ?? value("type"))?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased().nilIfEmpty,"""

new_q = """        return SendRequest(
            target: value("target")?.trimmingCharacters(in: .whitespacesAndNewlines) ?? "",
            text: value("text")?.trimmingCharacters(in: .whitespacesAndNewlines) ?? "",
            expectedWindowTitle: value("expectedWindowTitle")?.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty,
            deliveryType: (value("delivery.type") ?? value("type"))?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased().nilIfEmpty,"""

assert old_q in src, "sendRequestFromQueryItems block not found"
src = src.replace(old_q, new_q, 1)

# 5. Add pre-paste AX window title verification in sendViaUISearch
old_send_fn = """    func sendViaUISearch(target: String, text: String, filePath: String? = nil) -> (success: Bool, reason: String) {
        let nav = navigateToTargetChat(target: target)
        guard nav.success else {
            return nav
        }

        let d = config.uiDelays"""

new_send_fn = """    private func axStringValues(of element: AXUIElement) -> [String] {
        var values: [String] = []
        for attr in [kAXTitleAttribute as CFString, kAXDescriptionAttribute as CFString, kAXValueAttribute as CFString] {
            var raw: CFTypeRef?
            if AXUIElementCopyAttributeValue(element, attr, &raw) == .success, let raw {
                if let s = raw as? String, !s.isEmpty {
                    values.append(s)
                } else if let ns = raw as? NSAttributedString, !ns.string.isEmpty {
                    values.append(ns.string)
                }
            }
        }
        return values
    }

    private func mainWindowTreeContains(_ element: AXUIElement, text: String, maxDepth: Int) -> Bool {
        if axStringValues(of: element).contains(where: { $0.contains(text) }) {
            return true
        }
        guard maxDepth > 0 else { return false }
        for attr in [kAXChildrenAttribute as CFString, "AXVisibleChildren" as CFString] {
            var rawChildren: CFTypeRef?
            if AXUIElementCopyAttributeValue(element, attr, &rawChildren) == .success,
               let children = rawChildren as? [AXUIElement] {
                for child in children {
                    if mainWindowTreeContains(child, text: text, maxDepth: maxDepth - 1) {
                        return true
                    }
                }
            }
        }
        return false
    }

    private func verifyMainWeChatWindowContains(_ expectedTitle: String) -> Bool {
        guard AXIsProcessTrusted() else { return false }
        guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: "com.tencent.xinWeChat").first else {
            return false
        }
        let appElement = AXUIElementCreateApplication(app.processIdentifier)
        var rawWindows: CFTypeRef?
        let rc = AXUIElementCopyAttributeValue(appElement, kAXWindowsAttribute as CFString, &rawWindows)
        guard rc == .success, let windows = rawWindows as? [AXUIElement], !windows.isEmpty else {
            return false
        }
        var mainWin = windows[0]
        for w in windows {
            var rawTitle: CFTypeRef?
            if AXUIElementCopyAttributeValue(w, kAXTitleAttribute as CFString, &rawTitle) == .success,
               let title = rawTitle as? String,
               title.trimmingCharacters(in: .whitespacesAndNewlines) == "微信" {
                mainWin = w
                break
            }
        }
        return mainWindowTreeContains(mainWin, text: expectedTitle, maxDepth: 12)
    }

    func sendViaUISearch(
        target: String,
        text: String,
        filePath: String? = nil,
        expectedWindowTitle: String? = nil
    ) -> (success: Bool, reason: String) {
        let nav = navigateToTargetChat(target: target)
        guard nav.success else {
            return nav
        }

        if let expectedWindowTitle, !expectedWindowTitle.isEmpty {
            if !verifyMainWeChatWindowContains(expectedWindowTitle) {
                log("ERROR: WINDOW_TITLE_MISMATCH expected=\\(expectedWindowTitle)")
                return (false, "WINDOW_TITLE_MISMATCH: expected \\(expectedWindowTitle)")
            }
            logDebug("WINDOW_TITLE_VERIFIED expected=\\(expectedWindowTitle)")
        }

        let d = config.uiDelays"""

assert old_send_fn in src, "sendViaUISearch block not found"
src = src.replace(old_send_fn, new_send_fn, 1)

path.write_text(src, encoding="utf-8")
print("Patched WeChatBridge.swift successfully")
PY

env CLANG_MODULE_CACHE_PATH="$MOD_CACHE" SDKROOT="$SDK_PATH" \
  swiftc -module-cache-path "$MOD_CACHE" "$SRC_STAGE"/*.swift -o "$OUT_BIN"
echo "Built enhanced WeChatBridge binary: $OUT_BIN"
