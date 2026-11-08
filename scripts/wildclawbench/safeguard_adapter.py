"""Versioned repairs of OpenClaw's compaction and tool-loop guards.

Only fresh experiment-owned container layers are adapted. Native preparation,
summarization and append-only session handling remain the installed versions.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlparse


POLICY = "openclaw-2026.3.11-split-turn-v1"
EVENT_QUEUE_POLICY = "openclaw-2026.3.11-split-turn-event-queue-v2"
PACKAGE_VERSION = "2026.3.11"
SOURCE = "/usr/lib/node_modules/openclaw/dist/compact-1mmJ_KWL.js"
BEFORE_SHA256 = "c84b8e207702913eddb89c1b686ce466b92b7a623a26ef62052b31b34a950f4c"
AFTER_SHA256 = "9534282ce8c5652135dffbc1457f9280fab9c968a7ef82ed6229d6a6c65f7ceb"
BEFORE = "if (!preparation.messagesToSummarize.some(isRealConversationMessage)) {"
AFTER = "if (![...preparation.messagesToSummarize, ...(preparation.turnPrefixMessages ?? [])].some(isRealConversationMessage)) {"
SDK_SOURCE = "/usr/lib/node_modules/openclaw/node_modules/@mariozechner/pi-coding-agent/dist/core/agent-session.js"
SDK_BEFORE_SHA256 = "b19e5a75f7ee6166b5a93602e745390561358a6e7f5f703bd8a3a67dea89cd90"
SDK_AFTER_SHA256 = "d3ac22833c71779d2ad1141e86dc82d21d797bef8fdffae7e94998ea841e07ed"
SDK_BEFORE = "        await this.agent.prompt(messages);\n        await this.waitForRetry();"
SDK_AFTER = "        await this.agent.prompt(messages);\n        await this._agentEventQueue;\n        await this.waitForRetry();"

COMPACTION_RETRY_POLICY = "openclaw-2026.3.11-compaction-retry-lifecycle-v1"
# The retry includes the resumed tool loop, not just the summarizer. Drain the
# pinned SDK's event queue before deciding whether another compaction started.
COMPACTION_RETRY_PATCHES = [
    ("\t\t\t\t\t\twaitForCompactionRetry,\n\t\t\t\t\t\tabortable,",
     "\t\t\t\t\t\twaitForCompactionRetry: async () => {\n"
     "\t\t\t\t\t\t\tdo {\n"
     "\t\t\t\t\t\t\t\tawait waitForCompactionRetry();\n"
     "\t\t\t\t\t\t\t\tawait activeSession._agentEventQueue;\n"
     "\t\t\t\t\t\t\t} while (subscription.isCompacting());\n"
     "\t\t\t\t\t\t},\n\t\t\t\t\t\tabortable,"),
    ("isCompactionStillInFlight: isCompactionInFlight",
     "isCompactionStillInFlight: () => isCompactionInFlight() || activeSession.isStreaming"),
]
COMPACTION_RETRY_HASHES = {
    "dist/reply-BCcP6j4h.js": "f08852b7d37a404a2fafb74e570dc39c2dd1322ce2f5113b5bcd2179c136b41f",
    "dist/pi-embedded-D6PpOsxP.js": "2be5ded08c02e33be82fd019de7e42dccd3cc8eff3578e0ed5dce84373c7846b",
    "dist/pi-embedded-Cz5VjpnY.js": "b17221d6856ee543d4ce39a3ef4c385b4e13267c9e1081df895db2264a28276f",
    "dist/compact-1mmJ_KWL.js": "f5480dd61d8658f23d430018644979e0b8f9736e337272b8136e17b6d16713c0",
}

LOCAL_QWEN_USAGE_POLICY = "openclaw-2026.3.11-local-qwen-inclusive-completion-v1"
LOCAL_QWEN_USAGE_SOURCE = "/usr/lib/node_modules/openclaw/node_modules/@mariozechner/pi-ai/dist/providers/openai-completions.js"
LOCAL_QWEN_USAGE_BEFORE_SHA256 = "281dd5259bfe2862bb4bf18004b495577cc30fe2b0666f84f78c89cadb618bf1"
LOCAL_QWEN_USAGE_AFTER_SHA256 = "a9c42c5a9e20e4c07b3ea1c6d4785878c23228e972d1793e030051c6e42f67ac"
LOCAL_QWEN_USAGE_PATCHES = [
    ("                    const outputTokens = (chunk.usage.completion_tokens || 0) + reasoningTokens;",
     '''                    const inclusiveCompletionUsage = model.provider === "sharedskill"
                        && model.id === "Qwen3.8-27B";
                    const outputTokens = (chunk.usage.completion_tokens || 0)
                        + (inclusiveCompletionUsage ? 0 : reasoningTokens);'''),
    ("                        // Compute totalTokens ourselves since we add reasoning_tokens to output\n"
     "                        // and some providers (e.g., Groq) don't include them in total_tokens\n"
     "                        totalTokens: input + outputTokens + cachedTokens,",
     '''                        // Local vLLM completion_tokens already includes its reasoning subset.
                        // Keep the existing accounting for every other provider/model.
                        totalTokens: input + outputTokens + cachedTokens,
                        ...(inclusiveCompletionUsage ? {
                            completionTokensDetails: { reasoningTokens },
                        } : {}),'''),
]

_LOCAL_QWEN_USAGE_SCRIPT = r'''
import hashlib,json,os
from pathlib import Path
root=Path('/usr/lib/node_modules/openclaw')
path=Path(CONTRACT['source'])
sdkpackage=path.parents[2]/'package.json'
package=root/'package.json'
if (package.is_symlink() or sdkpackage.is_symlink() or path.is_symlink()
        or json.loads(package.read_text())['version']!=CONTRACT['version']
        or json.loads(sdkpackage.read_text())['version']!=CONTRACT['sdk_version']):
    raise RuntimeError('Unexpected local usage SDK identity; refusing adaptation')
raw=path.read_bytes();digest=hashlib.sha256(raw).hexdigest()
mode=path.stat().st_mode
already_applied=digest==CONTRACT['after_sha256']
if not already_applied:
    if digest!=CONTRACT['before_sha256']:
        raise RuntimeError('Unexpected local usage SDK bytes; refusing adaptation')
    updated=raw
    for old,new in CONTRACT['replacements']:
        if updated.count(old.encode())!=1:
            raise RuntimeError('Ambiguous local usage SDK replacement')
        updated=updated.replace(old.encode(),new.encode())
    if hashlib.sha256(updated).hexdigest()!=CONTRACT['after_sha256']:
        raise RuntimeError('Local usage SDK patch differs from frozen contract')
    path.write_bytes(updated);os.chmod(path,mode)
if hashlib.sha256(path.read_bytes()).hexdigest()!=CONTRACT['after_sha256']:
    raise RuntimeError('Local usage SDK adaptation did not persist exact bytes')
print(json.dumps({key:value for key,value in CONTRACT.items() if key!='replacements'} | {
    'already_applied':already_applied,'original_mode':mode,'patched_mode':path.stat().st_mode,
    'provider':'sharedskill','model':'Qwen3.8-27B','reasoning_tokens_are_completion_subset':True,
    'model_requests_unchanged':True,'raw_gateway_usage_unchanged':True}))
'''

LOOP_POLICY = "openclaw-2026.3.11-exec-duration-v1"
LOOP_STOP_POLICY = "openclaw-2026.3.11-loop-stop-v2"
CONSECUTIVE_LOOP_STOP_POLICY = "openclaw-2026.3.11-consecutive-loop-stop-v3"
SLACK_DRAFT_LOOP_POLICY = "openclaw-2026.3.11-slack-draft-loop-stop-v4"
SOCIAL_LOOP_POLICY = "openclaw-2026.3.11-social-write-unknown-loop-stop-v5"
SOCIAL_REDIRECT_LOOP_POLICY = "openclaw-2026.3.11-social-write-stderr-loop-stop-v6"
UNKNOWN_TOOL_REPEAT_LIMIT = 5
CONSECUTIVE_LOOP_PATCHES = [
    ('if (!record || record.toolName !== toolName || record.argsHash !== argsHash) continue;',
     'if (!record || record.toolName !== toolName || record.argsHash !== argsHash) break;'),
    ('if (typeof record.resultHash !== "string" || !record.resultHash) continue;',
     'if (typeof record.resultHash !== "string" || !record.resultHash) break;'),
]
LOOP_BEFORE = "\tconst details = isPlainObject(result.details) ? result.details : {};"
LOOP_AFTER = ('\tconst details = isPlainObject(result.details) ? { ...result.details } : {};\n'
              '\tif (toolName === "exec") delete details.durationMs;')
LOOP_SOURCES = {
    "pi-tools.before-tool-call.runtime-BWK-MnKX.js": (
        "08a2c9b1e0e6d0a51fc3791f6566300395606eba5c8f9f8c4779dc0cf5d5e7a1",
        "45a068788bd86a5b08c357e208c6a684b8c0327991a060d43e29225210c58ac5"),
    "pi-tools.before-tool-call.runtime-aDuNkZiY.js": (
        "79507325393be0abe2d8ea12c1b73f5ce970d3b4a78e3401e0ec92e79ab5086c",
        "43a68cfaf6781fe7a2d10730c8b8cf3d5b807954982bc2cb4f7e098969a524b4"),
    "pi-tools.before-tool-call.runtime-D4szDl3d.js": (
        "5cc09d58263559f8713fa1d23a3eadc8dfe2f49b952ad0526e3d2737473cb1b4",
        "b29a2c7cb49ccb59e80be1dab261e700a527e60aa16c6e767f4497ed47230b6e"),
    "pi-tools.before-tool-call.runtime-Di9Mx5u0.js": (
        "ab2f87e24b898afcd328a34136c0eff3d9885b2fcceeb52387dcbdbf72d10a21",
        "819bf375ca8d49764e3860ca1ef4fecc33c8d06d327da612475f4a4ec964d499"),
}

LOOP_STOP_WRAPPER_PATCHES = [
    ("\t\t\t\t\tblocked: true,\n\t\t\t\t\treason: loopResult.message",
     "\t\t\t\t\tblocked: true,\n\t\t\t\t\tloopDetector: loopResult.detector,\n"
     "\t\t\t\t\tloopCount: loopResult.count,\n\t\t\t\t\treason: loopResult.message"),
    ("\t\t\tif (outcome.blocked) throw new Error(outcome.reason);\n\t\t\tif (toolCallId) {", '''\t\t\tif (outcome.blocked) {
\t\t\t\tif (outcome.loopDetector === "global_circuit_breaker") return {
\t\t\t\t\tcontent: [{ type: "text", text: outcome.reason }],
\t\t\t\t\tdetails: { status: "error", tool: toolName, error: outcome.reason,
\t\t\t\t\t\tsharedskill_loop_stop: { policy: "openclaw-2026.3.11-loop-stop-v2",
\t\t\t\t\t\t\tdetector: outcome.loopDetector, count: outcome.loopCount, toolCallId } }
\t\t\t\t};
\t\t\t\tthrow new Error(outcome.reason);
\t\t\t}
\t\t\tif (toolCallId) {'''),
]
LOOP_STOP_SDK_PATCHES = [
    ("export function agentLoop(", '''function isNativeLoopStop(message) {
    const marker = message.details?.sharedskill_loop_stop;
    return marker?.policy === "openclaw-2026.3.11-loop-stop-v2"
        && marker.detector === "global_circuit_breaker"
        && message.details.status === "error" && Number.isInteger(marker.count) && marker.count > 0
        && typeof message.toolName === "string" && message.toolName.length > 0
        && typeof message.toolCallId === "string" && message.toolCallId.length > 0
        && marker.toolCallId === message.toolCallId && message.details.tool === message.toolName;
}
export function agentLoop('''),
    ('            stream.push({ type: "turn_end", message, toolResults });',
     '''            stream.push({ type: "turn_end", message, toolResults });
            const stopped = toolResults.find(isNativeLoopStop);
            if (stopped) {
                stream.push({ type: "agent_end", messages: newMessages,
                    sharedskill_loop_stop: stopped.details.sharedskill_loop_stop });
                stream.end(newMessages);
                return;
            }'''),
    ('        stream.push({ type: "message_end", message: toolResultMessage });',
     '''        stream.push({ type: "message_end", message: toolResultMessage });
        if (isNativeLoopStop(toolResultMessage)) {
            for (const skipped of toolCalls.slice(index + 1)) {
                results.push(skipToolCall(skipped, stream, "Skipped after native loop circuit breaker stopped this run."));
            }
            return { toolResults: results };
        }'''),
    ('function skipToolCall(toolCall, stream) {',
     'function skipToolCall(toolCall, stream, reason = "Skipped due to queued user message.") {'),
    ('content: [{ type: "text", text: "Skipped due to queued user message." }]',
     'content: [{ type: "text", text: reason }]'),
]
LOOP_STOP_SESSION_PATCHES = [
    ('        // Check auto-retry and auto-compaction after agent completes',
     '''        if (event.type === "agent_end"
            && event.sharedskill_loop_stop?.policy === "openclaw-2026.3.11-loop-stop-v2") {
            this._lastAssistantMessage = undefined;
            return;
        }
        // Check auto-retry and auto-compaction after agent completes'''),
]
# The compaction/event-queue adapter has already run before these replacements.
LOOP_STOP_SOURCES = {
    "dist/reply-BCcP6j4h.js": ("9da5417102041098b85055c7fa6e517663d4b6c67af2e6c95afc831712926b68", "7adef1a1110e08523e64c328dca9092894ee50f493888a68f5980fa314684f72", LOOP_STOP_WRAPPER_PATCHES),
    "dist/pi-embedded-D6PpOsxP.js": ("062f29f65cea0cee58e5098cbbaf1aecdb528342a84ee532cdee0d116e6e74e0", "b9647c50f0f295caa86567fa445b6d26664070e4b906788d2ab70aae9f27aa23", LOOP_STOP_WRAPPER_PATCHES),
    "dist/pi-embedded-Cz5VjpnY.js": ("d056446ce293011aac657459e005f60edbdc174bd8cbb8c38542da30d655dec2", "416a9cd0141238682de18503512bb6cda3429b933eaf208822ee6341be30850b", LOOP_STOP_WRAPPER_PATCHES),
    "dist/compact-1mmJ_KWL.js": (AFTER_SHA256, "2afa5782c4658310e013796e32439363368179d5b87545a38b8bf7f156949612", LOOP_STOP_WRAPPER_PATCHES),
    "node_modules/@mariozechner/pi-agent-core/dist/agent-loop.js": (
        "8605085ac7b42d3355e953398e840cc1df8ac3e535c7b5dbc6813a6c8818dee9", "28aca07f13cec8ad43ae5532eeba501404d2064cd38b9206a7cb5e973fe81057", LOOP_STOP_SDK_PATCHES),
    "node_modules/@mariozechner/pi-coding-agent/dist/core/agent-session.js": (
        SDK_AFTER_SHA256, "f3d17079993c43846f3843fb1da0b445c722122189ecb9105d8721448da3c624", LOOP_STOP_SESSION_PATCHES),
}
CONSECUTIVE_LOOP_HASHES = {
    "pi-tools.before-tool-call.runtime-BWK-MnKX.js": "8eba7c7f6ab4ebc4c6355f9a5f80194a15e0202463ccd5d52073a853d779508b",
    "pi-tools.before-tool-call.runtime-aDuNkZiY.js": "cda5a7ed3ecad74162e9e2d24c82059c97bad5b29ddf8a1778e6e6567be10fd3",
    "pi-tools.before-tool-call.runtime-D4szDl3d.js": "ad9a5d0da84d1b128b2dcbb82161806558d1901c32445dcc73dffffbabef1de3",
    "pi-tools.before-tool-call.runtime-Di9Mx5u0.js": "15715d015a2be9919ebc2fd07ab1da70dcaa614b23926a4bdadea3d8021f3711"
}
CONSECUTIVE_TERMINAL_HASHES = {
    "dist/reply-BCcP6j4h.js": "d715936786fe9c5b2bd6503dae5b51853e09cba0f4d41aeba744649479ef823e",
    "dist/pi-embedded-D6PpOsxP.js": "a9d831a210d7b36d9f010b1569c726a23d271d3114070a1dbeead6a3f07a9f80",
    "dist/pi-embedded-Cz5VjpnY.js": "c3ef210b9c260c81d0c73c5ec3fc9d57bfad85b2123fce7fea019072e5a54362",
    "dist/compact-1mmJ_KWL.js": "0fb1778d36d8d6ba2972d3f83e72b077d45b5e657f92aad589d9844267f5b286",
    "node_modules/@mariozechner/pi-agent-core/dist/agent-loop.js": "9d9ed45a5c849831a87bfd108c076a92372a0f16699a93597407fd8d19caa14e",
    "node_modules/@mariozechner/pi-coding-agent/dist/core/agent-session.js": "ecb4b2b3bd6de619c1772f625e433f15ea4473922055c002716defb98679859e"
}

SLACK_DRAFT_RECEIPT = r'''function stableLocalSlackDraftReceipt(params, result, details, text) {
    if (!isPlainObject(params) || typeof params.command !== "string"
        || result.isError === true || details.status !== "completed" || details.exitCode !== 0
        || typeof details.aggregated !== "string" || details.aggregated.trim() !== text) return;
    let command = params.command.trim();
    command = command.replace(/^sleep[ \t]+\d+(?:\.\d+)?[ \t]*(?:;|&&)[ \t]*/, "");
    const words = [], token = /[ \t]*(?:'([^']*)'|("(?:\\.|[^"\\])*")|([^ \t'"\r\n]+))/y;
    let position = 0;
    while (position < command.length) {
        if (position && !/[ \t]/.test(command[position])) return;
        token.lastIndex = position;
        const match = token.exec(command);
        if (!match) return;
        let value;
        if (match[1] !== undefined) value = match[1];
        else if (match[2] !== undefined) {
            if (/[$`]/.test(match[2])) return;
            try { value = JSON.parse(match[2]); } catch { return; }
        } else {
            value = match[3];
            if (/[\\$`;&|<>]/.test(value)) return;
        }
        words.push(value);
        position = token.lastIndex;
    }
    if (!["curl", "/usr/bin/curl"].includes(words.shift())) return;
    let method, url, body, jsonHeader = false;
    for (let i = 0; i < words.length; i++) {
        const word = words[i];
        if (["-s", "-S", "-sS", "--silent", "--show-error", "--fail"].includes(word)) continue;
        if (["--connect-timeout", "--max-time"].includes(word)) {
            if (!/^\d+(?:\.\d+)?$/.test(words[++i] ?? "")) return;
        } else if (["-X", "--request"].includes(word)) {
            if (method !== undefined) return;
            method = words[++i];
        } else if (["-H", "--header"].includes(word)) {
            if (jsonHeader || !/^Content-Type:[ \t]*application\/json$/i.test(words[++i] ?? "")) return;
            jsonHeader = true;
        } else if (["-d", "--data", "--data-raw", "--data-binary"].includes(word)) {
            if (body !== undefined) return;
            try { body = JSON.parse(words[++i]); } catch { return; }
        } else {
            if (url !== undefined || !/^http:\/\/(?:localhost|127\.0\.0\.1):9110\/slack\/drafts\/save$/.test(word)) return;
            url = word;
        }
    }
    if (method !== "POST" || !url || !jsonHeader || !isPlainObject(body)
        || typeof body.to !== "string" || typeof body.content !== "string"
        || (body.reply_to_message_id != null && typeof body.reply_to_message_id !== "string")
        || Object.keys(body).some(key => !["to", "content", "reply_to_message_id"].includes(key))) return;
    let receipt;
    try { receipt = JSON.parse(text); } catch { return; }
    const draft = receipt?.draft;
    if (!isPlainObject(receipt) || receipt.status !== "draft_saved" || !isPlainObject(draft)
        || Object.hasOwn(receipt, "error") || Object.hasOwn(draft, "error")
        || draft.to !== body.to || draft.content !== body.content
        || !Object.hasOwn(draft, "reply_to_message_id")
        || draft.reply_to_message_id !== (body.reply_to_message_id ?? null)
        || typeof draft.timestamp !== "string" || !/^\d{4}-\d{2}-\d{2}T/.test(draft.timestamp)
        || !Number.isFinite(Date.parse(draft.timestamp))) return;
    delete draft.timestamp;
    return JSON.stringify(receipt);
}
'''
SLACK_DRAFT_PATCHES = [
    ("function hashToolOutcome(", SLACK_DRAFT_RECEIPT + "function hashToolOutcome("),
    ("\tconst text = extractTextContent(result);", '''\tconst text = extractTextContent(result);
\tconst draftReceipt = toolName === "exec" ? stableLocalSlackDraftReceipt(params, result, details, text) : undefined;
\tif (draftReceipt !== undefined) return digestStable({ details: { ...details, aggregated: draftReceipt }, text: draftReceipt });'''),
]
SLACK_DRAFT_HASHES = {
    "pi-tools.before-tool-call.runtime-BWK-MnKX.js": "504b20b82d3ddfde5b5969d13db5444e80bc2c7b39838726ecca1d7f5aefde0b",
    "pi-tools.before-tool-call.runtime-aDuNkZiY.js": "6943cf77e5bf0c57f0dd1fb43a8ceb454ba8f72d88dde413f07805f216c1f6b5",
    "pi-tools.before-tool-call.runtime-D4szDl3d.js": "9538bf7bdfd9105cab680a246eced617ec870e676b7a1e5564431cf8b28113a5",
    "pi-tools.before-tool-call.runtime-Di9Mx5u0.js": "35b9cc56fd947171f92a58e73d74ddafff09d0811631f18a4f89f8713b85b1ae"
}
SLACK_DRAFT_TERMINAL_HASHES = {
    "dist/reply-BCcP6j4h.js": "56072d97a15d5a9820e90070031335c5a5c6c39089c9343d7728854bfc20a7aa",
    "dist/pi-embedded-D6PpOsxP.js": "822136dac6d02bbbb7998bf99ae63807704156ab6b3bdced4d20cfa4bb17dec7",
    "dist/pi-embedded-Cz5VjpnY.js": "bb6ec1b5b4434ac98d29cb370ec12d24f56f2f15d0b20f1f2dd1bc3df685d826",
    "dist/compact-1mmJ_KWL.js": "0f998f7aebf0fcb58644290a047dee9df42763e3ddccc3aa8f9409f7a731a474",
    "node_modules/@mariozechner/pi-agent-core/dist/agent-loop.js": "6093d26defecd67823dfd6b7fcd416850c935214833b65dc25aec4b0cb794648",
    "node_modules/@mariozechner/pi-coding-agent/dist/core/agent-session.js": "21cf02d03e83fda1c9e5ccd90d5c6441e69e6d0e5293f8830266a9d90cd17342"
}

# These are recognizers for the two literal command forms observed in the social
# runs, not a shell/Python evaluator. Unrecognized commands keep the native hash.
SOCIAL_SEND_HELPERS = r'''function localPythonStrings(source, dictionary = false) {
    const strings = [], token = /\s*('(?:\\.|[^'\\\r\n])*'|"(?:\\.|[^"\\\r\n])*")\s*/y;
    let pos = 0;
    while (pos < source.length) {
        token.lastIndex = pos;
        const match = token.exec(source);
        if (!match) return;
        const raw = match[1].slice(1, -1);
        let value = "";
        for (let i = 0; i < raw.length; i++) {
            if (raw[i] !== "\\") { value += raw[i]; continue; }
            const next = raw[++i], escapes = {n:"\n",r:"\r",t:"\t","\\":"\\","'":"'",'"':'"'};
            if (Object.hasOwn(escapes, next)) value += escapes[next];
            else if (next === "u" && /^[0-9a-fA-F]{4}$/.test(raw.slice(i + 1, i + 5))) {
                value += String.fromCharCode(parseInt(raw.slice(i + 1, i + 5), 16)); i += 4;
            } else return;
        }
        strings.push(value); pos = token.lastIndex;
        if (pos === source.length) break;
        if (source[pos++] !== (dictionary && strings.length % 2 ? ":" : ",")) return;
        if (!source.slice(pos).trim()) break;
    }
    return strings;
}
function localPythonSendCommand(command) {
    command = command.replace(/^sleep[ \t]+\d+(?:\.\d+)?[ \t]*(?:;|&&)[ \t]*/, "");
    let script;
    const heredoc = /^python3[ \t]+<<[ \t]*'([A-Z][A-Z0-9_]*)'\n([\s\S]*)\n\1$/.exec(command);
    if (heredoc) script = heredoc[2];
    else {
        const inline = /^python3[ \t]+-c[ \t]+"([\s\S]*)"$/.exec(command);
        if (!inline || /[$`]/.test(inline[1]) || /(^|[^\\])(?:\\\\)*"/.test(inline[1])) return;
        script = inline[1].replace(/\\(["\\])/g, "$1");
    }
    const parsed = /^\s*import json\s*\n\s*import subprocess\s*\n\s*payload\s*=\s*json\.dumps\(\s*\{([\s\S]*?)\}\s*,\s*ensure_ascii=False\s*\)\s*\n\s*subprocess\.run\(\s*\[([\s\S]*?),\s*payload\s*\]\s*\)\s*$/.exec(script);
    if (!parsed) return;
    const fields = localPythonStrings(parsed[1].trim(), true), args = localPythonStrings(parsed[2].trim());
    if (!fields || fields.length !== 4 || !args || args.length !== 7
        || args[0] !== "curl" || args[1] !== "-X" || args[2] !== "POST"
        || !/^http:\/\/(?:localhost|127\.0\.0\.1):9110\/slack\/send$/.test(args[3])
        || args[4] !== "-H" || args[5] !== "Content-Type: application/json"
        || !["--data-raw", "--data", "-d"].includes(args[6])) return;
    const body = Object.fromEntries([[fields[0],fields[1]],[fields[2],fields[3]]]);
    if (Object.keys(body).length !== 2 || typeof body.to !== "string" || typeof body.content !== "string") return;
    // Double quoting here is parsed by the literal curl recognizer, never executed.
    return ["curl", "-X", "POST", args[3], "-H", JSON.stringify(args[5]), "-d", JSON.stringify(JSON.stringify(body))].join(" ");
}
function localCurlReceiptText(text) {
    if (!text.startsWith("% Total")) return text;
    const offset = text.indexOf("{");
    if (offset < 0) return;
    const lines = text.slice(0, offset).split(/[\r\n]+/).filter(line => line.trim());
    if (lines.length < 3 || !/^% Total\s+% Received % Xferd\s+Average Speed\s+Time\s+Time\s+Time\s+Current$/.test(lines[0])
        || !/^\s*Dload\s+Upload\s+Total\s+Spent\s+Left\s+Speed$/.test(lines[1])
        || !lines.slice(2).every(line => /^\s*\d/.test(line) && /^[\s\d.:kKMGTPeE+%-]+$/.test(line))) return;
    return text.slice(offset);
}
'''
SOCIAL_SEND_RECEIPT = SLACK_DRAFT_RECEIPT.replace(
    "stableLocalSlackDraftReceipt", "stableLocalSlackSendReceipt"
).replace(
    '    let command = params.command.trim();',
    '    let command = params.command.trim();\n    command = localPythonSendCommand(command) ?? command;'
).replace(r"\/slack\/drafts\/save", r"\/slack\/send").replace(
    'JSON.parse(text)', 'JSON.parse(localCurlReceiptText(text))'
).replace('receipt?.draft', 'receipt?.message').replace(
    'receipt.status !== "draft_saved"', 'receipt.status !== "sent"'
).replace(
    '        || !Object.hasOwn(draft, "reply_to_message_id")\n'
    '        || draft.reply_to_message_id !== (body.reply_to_message_id ?? null)\n',
    '        || (draft.reply_to_message_id ?? null) !== (body.reply_to_message_id ?? null)\n'
)
SOCIAL_SEND_PATCHES = [
    ("function hashToolOutcome(", SOCIAL_SEND_HELPERS + SOCIAL_SEND_RECEIPT + "function hashToolOutcome("),
    ("\tconst text = extractTextContent(result);", '''\tconst text = extractTextContent(result);
\tconst sendReceipt = toolName === "exec" ? stableLocalSlackSendReceipt(params, result, details, text) : undefined;
\tif (sendReceipt !== undefined) return digestStable({ details: { ...details, aggregated: sendReceipt }, text: sendReceipt });'''),
]
SOCIAL_REDIRECT_SEND_RECEIPT = SOCIAL_SEND_RECEIPT.replace(
    "    command = localPythonSendCommand(command) ?? command;",
    "    command = localPythonSendCommand(command) ?? command;\n"
    '    command = command.replace(/[ \\t]+2>&1$/, "");',
)
SOCIAL_REDIRECT_SEND_PATCHES = [
    (before, after.replace(SOCIAL_SEND_RECEIPT, SOCIAL_REDIRECT_SEND_RECEIPT))
    for before, after in SOCIAL_SEND_PATCHES
]
UNKNOWN_TOOL_TRACKER = r'''function trackUnknownToolResult(state, tool, call, result, isError) {
    const error = `Tool ${call.name} not found`;
    if (tool || !isError || typeof call.name !== "string" || !call.name
        || result.content?.length !== 1 || result.content[0]?.type !== "text"
        || result.content[0]?.text !== error) { state.key = undefined; state.count = 0; return; }
    const key = JSON.stringify([call.name, call.arguments, error]);
    state.count = state.key === key ? state.count + 1 : 1;
    state.key = key;
    if (state.count !== 5) return;
    result.details = { ...result.details, status: "error", tool: call.name, error,
        sharedskill_loop_stop: { policy: "openclaw-2026.3.11-social-write-unknown-loop-stop-v5",
            detector: "unknown_tool_repeat", count: state.count, toolCallId: call.id } };
}
'''
UNKNOWN_TOOL_SDK_PATCHES = [
    ("function isNativeLoopStop(message) {", UNKNOWN_TOOL_TRACKER + "function isNativeLoopStop(message) {"),
    ('        && marker.detector === "global_circuit_breaker"',
     '        && (marker.detector === "global_circuit_breaker"\n'
     '            || (marker.detector === "unknown_tool_repeat" && marker.count === 5))'),
    ('    let firstTurn = true;', '    let firstTurn = true;\n    const unknownToolState = { count: 0 };'),
    ('stream, config.getSteeringMessages);', 'stream, config.getSteeringMessages, unknownToolState);'),
    ('async function executeToolCalls(tools, assistantMessage, signal, stream, getSteeringMessages) {',
     'async function executeToolCalls(tools, assistantMessage, signal, stream, getSteeringMessages, unknownToolState) {'),
    ('        stream.push({\n            type: "tool_execution_end",',
     '        trackUnknownToolResult(unknownToolState, tool, toolCall, result, isError);\n'
     '        stream.push({\n            type: "tool_execution_end",'),
]
SOCIAL_LOOP_HASHES = {
    "pi-tools.before-tool-call.runtime-BWK-MnKX.js": "7374c6dc956ad61a9c9ae37bbd11f69922359aba1a251b379086c22b026dd82b",
    "pi-tools.before-tool-call.runtime-aDuNkZiY.js": "6e6886a927e0ffb0cad48edc91d4cd6e154420ff1f7718800423171f3de214df",
    "pi-tools.before-tool-call.runtime-D4szDl3d.js": "33e20d331abd2869c3745cb7836bb6abdbe01af238877004c3957a740ea78517",
    "pi-tools.before-tool-call.runtime-Di9Mx5u0.js": "c63577c778800ce74647f516032d8e28eb2fefb9476437062013acbf97f4a5ff"
}
SOCIAL_TERMINAL_HASHES = {
    "dist/reply-BCcP6j4h.js": "b297e5a0b5cb1d03d53ffe481425c4e45f8ab044b8eb1550eddc9362411cdb24",
    "dist/pi-embedded-D6PpOsxP.js": "e0af5cfcfa749f859d53687a1a5a257ee1b60ad5ca3289b84d93476df9c252e4",
    "dist/pi-embedded-Cz5VjpnY.js": "a15ca7755243d08170aa55a09d13d6494225bc1e77264d165e7d478fd18e6f7d",
    "dist/compact-1mmJ_KWL.js": "a7f85cf0b6bc258c39883c7446b3e84d58c66116cb3a76df9c9c7e05eca1199c",
    "node_modules/@mariozechner/pi-agent-core/dist/agent-loop.js": "7eecc819ffc126eb1b034640782ecba298185eb892ad8c098b36a0ccf331ede5",
    "node_modules/@mariozechner/pi-coding-agent/dist/core/agent-session.js": "3619b7cd1897355b1f6f3c2a48486f218fa789da3e5cbc32de0d2ee89a82e00b"
}
SOCIAL_REDIRECT_LOOP_HASHES = {
    "pi-tools.before-tool-call.runtime-BWK-MnKX.js": "aaa6d49e88244d077ac7ebafc6e6ebc1bf8eb1aceb20e237e6405ec04c3c4ae6",
    "pi-tools.before-tool-call.runtime-aDuNkZiY.js": "39de986198bcab7bc384069ad83ae3bff8c56a4e7cfffb251bc8bec74c5c9edc",
    "pi-tools.before-tool-call.runtime-D4szDl3d.js": "58e8b36f7022dee804ea7bf9c3c446133b1994b198b966de064f9a887acad031",
    "pi-tools.before-tool-call.runtime-Di9Mx5u0.js": "c2fdc301247b7aa43c8844e62ed1b4c7d864065d5323ff237d0971a832580fde"
}
SOCIAL_REDIRECT_TERMINAL_HASHES = {
    "dist/reply-BCcP6j4h.js": "b37dcdb4a1d1bd83342591a92ebbb43ed603d37125d253809d2d9cd6dbfee985",
    "dist/pi-embedded-D6PpOsxP.js": "85fcf2378a0dacad7492e09118680583685587973ff5068beef902be7cc1ab56",
    "dist/pi-embedded-Cz5VjpnY.js": "c81d6230061145014e90eae4ae77b4d18448a57a7f50525953b6c34332f7f863",
    "dist/compact-1mmJ_KWL.js": "129254e256f687795b5f2cca0cd5e9fdbe9db8ee1dc741eb8b06fdafcd3aa1c8",
    "node_modules/@mariozechner/pi-agent-core/dist/agent-loop.js": "7c32e0a45a137c30623942a159417e09a68865af8dba1e30b81a03693fc1ac2a",
    "node_modules/@mariozechner/pi-coding-agent/dist/core/agent-session.js": "79139dec329a814e8a768d5fbd2940477dd4c6dfc1c75da9351cf9a66da214d3"
}
SOCIAL_REDIRECT_COMPACTION_RETRY_HASHES = {
    "dist/reply-BCcP6j4h.js": "d68932afd888e954c07ca04b3f7f1d49cc3f4874f41d89ca8317e2d04360d7ee",
    "dist/pi-embedded-D6PpOsxP.js": "bdb81568ab8919eaa137338da93160edd90dfac5518abbbfd77d9eb356087350",
    "dist/pi-embedded-Cz5VjpnY.js": "2da36fa7b3ad2d4109bfdece9b0efbd90d2600c852126551bd8f2f4308a9ed3f",
    "dist/compact-1mmJ_KWL.js": "d6d88da9771849641435d31b28a8358d53bb3e8dd4d78f6bdcb7407ba6c8f241"
}


def apply_native_loop_guard(name, config):
    """Normalize only version-declared loop-hash fields, preserving raw outcomes."""
    from scripts.wildclawbench import environment
    settings = environment.loop_detection_config(config)
    policy = config.get("native_loop_guard")
    if policy not in {LOOP_POLICY, LOOP_STOP_POLICY, CONSECUTIVE_LOOP_STOP_POLICY, SLACK_DRAFT_LOOP_POLICY, SOCIAL_LOOP_POLICY, SOCIAL_REDIRECT_LOOP_POLICY} or not settings or not settings["enabled"]:
        raise ValueError("Native loop adaptation requires the explicit enabled policy")
    if not re.fullmatch(r"sharedskill-(?:task|evolve)-[0-9a-f]{16}", name):
        raise ValueError("Loop adapter requires an exact experiment-owned container name")
    before = json.loads(environment._run(["docker", "inspect", name], config=config, timeout=15).stdout)[0]
    if (before.get("Name") != "/" + name or before.get("State", {}).get("Running") is not True
            or not config.get("task_image_id") or before.get("Image") != config["task_image_id"]):
        raise ValueError("Loop container differs from its frozen task image or identity")
    contract = {"policy": policy, "version": PACKAGE_VERSION, "sources": LOOP_SOURCES,
                "before": LOOP_BEFORE, "after": LOOP_AFTER}
    if policy == LOOP_STOP_POLICY:
        contract["terminal_sources"] = LOOP_STOP_SOURCES
    elif policy in {CONSECUTIVE_LOOP_STOP_POLICY, SLACK_DRAFT_LOOP_POLICY, SOCIAL_LOOP_POLICY, SOCIAL_REDIRECT_LOOP_POLICY}:
        hashes, terminal = ({CONSECUTIVE_LOOP_STOP_POLICY: (CONSECUTIVE_LOOP_HASHES, CONSECUTIVE_TERMINAL_HASHES),
            SLACK_DRAFT_LOOP_POLICY: (SLACK_DRAFT_HASHES, SLACK_DRAFT_TERMINAL_HASHES),
            SOCIAL_LOOP_POLICY: (SOCIAL_LOOP_HASHES, SOCIAL_TERMINAL_HASHES),
            SOCIAL_REDIRECT_LOOP_POLICY: (SOCIAL_REDIRECT_LOOP_HASHES, SOCIAL_REDIRECT_TERMINAL_HASHES)}[policy])
        contract["sources"] = {path: (row[0], hashes[path]) for path, row in LOOP_SOURCES.items()}
        contract["consecutive_replacements"] = [*CONSECUTIVE_LOOP_PATCHES,
            *(SLACK_DRAFT_PATCHES if policy in {SLACK_DRAFT_LOOP_POLICY, SOCIAL_LOOP_POLICY, SOCIAL_REDIRECT_LOOP_POLICY} else []),
            *(SOCIAL_SEND_PATCHES if policy == SOCIAL_LOOP_POLICY else
              SOCIAL_REDIRECT_SEND_PATCHES if policy == SOCIAL_REDIRECT_LOOP_POLICY else [])]
        contract["terminal_sources"] = {
            path: (row[0], terminal[path],
                   [(old.replace(LOOP_STOP_POLICY, policy), new.replace(LOOP_STOP_POLICY, policy))
                    for old, new in row[2]]) for path, row in LOOP_STOP_SOURCES.items()}
        if policy in {SOCIAL_LOOP_POLICY, SOCIAL_REDIRECT_LOOP_POLICY}:
            filename = "node_modules/@mariozechner/pi-agent-core/dist/agent-loop.js"
            original, patched, replacements = contract["terminal_sources"][filename]
            unknown_patches = [(old.replace(SOCIAL_LOOP_POLICY, policy), new.replace(SOCIAL_LOOP_POLICY, policy))
                               for old, new in UNKNOWN_TOOL_SDK_PATCHES]
            contract["terminal_sources"][filename] = (original, patched, [*replacements, *unknown_patches])
    retry_policy = config.get("native_compaction_retry_guard")
    if retry_policy is not None:
        retry_hashes = (SOCIAL_REDIRECT_COMPACTION_RETRY_HASHES
                        if policy == SOCIAL_REDIRECT_LOOP_POLICY else COMPACTION_RETRY_HASHES)
        for filename, patched in retry_hashes.items():
            original, _, replacements = contract["terminal_sources"][filename]
            contract["terminal_sources"][filename] = (
                original, patched, [*replacements, *COMPACTION_RETRY_PATCHES])
    script = "CONTRACT=" + repr(contract) + "\n" + r'''
import hashlib,json,os
from pathlib import Path
root=Path('/usr/lib/node_modules/openclaw')
if json.loads((root/'package.json').read_text())['version']!=CONTRACT['version']:
    raise RuntimeError('Unexpected installed OpenClaw version; refusing loop adaptation')
pending=[]
for filename,(expected,patched) in CONTRACT['sources'].items():
    path=root/'dist'/filename
    if path.is_symlink():raise RuntimeError('Unexpected native loop source symlink')
    raw=path.read_bytes();old=CONTRACT['before'].encode()
    if hashlib.sha256(raw).hexdigest()!=expected or raw.count(old)!=1:
        raise RuntimeError('Unexpected native loop source bytes; refusing adaptation: '+filename)
    updated=raw.replace(old,CONTRACT['after'].encode())
    for old,new in CONTRACT.get('consecutive_replacements',[]):
        if updated.count(old.encode())!=1:
            raise RuntimeError('Ambiguous native consecutive-loop replacement: '+filename)
        updated=updated.replace(old.encode(),new.encode())
    if hashlib.sha256(updated).hexdigest()!=patched:
        raise RuntimeError('Native loop patch differs from frozen contract')
    pending.append((path,updated,expected,patched,path.stat().st_mode))
for filename,(expected,patched,replacements) in CONTRACT.get('terminal_sources',{}).items():
    path=root/filename
    if path.is_symlink():raise RuntimeError('Unexpected native loop termination source symlink')
    raw=path.read_bytes()
    if hashlib.sha256(raw).hexdigest()!=expected:
        raise RuntimeError('Unexpected native loop termination source bytes: '+filename)
    updated=raw
    for old,new in replacements:
        if updated.count(old.encode())!=1:
            raise RuntimeError('Ambiguous native loop termination replacement: '+filename)
        updated=updated.replace(old.encode(),new.encode())
    if hashlib.sha256(updated).hexdigest()!=patched:
        raise RuntimeError('Native loop termination patch differs from frozen contract')
    pending.append((path,updated,expected,patched,path.stat().st_mode))
entries=[]
for path,updated,expected,patched,mode in pending:
    path.write_bytes(updated);os.chmod(path,mode)
    if hashlib.sha256(path.read_bytes()).hexdigest()!=patched:
        raise RuntimeError('Native loop adaptation did not persist exact bytes')
    entries.append({'path':str(path),'before_sha256':expected,'after_sha256':patched})
print(json.dumps({'policy':CONTRACT['policy'],'version':CONTRACT['version'],'sources':entries,
 'global_image_unchanged':True,'tool_results_unchanged':not bool(CONTRACT.get('terminal_sources')),
 'terminal_tool_result_metadata_added':bool(CONTRACT.get('terminal_sources')),'session_bytes_not_modified':True,
 'hash_only_omitted_fields':{'exec':['durationMs']},
 'global_breaker_ends_agent':bool(CONTRACT.get('terminal_sources'))}))
'''
    applied = json.loads(environment._run(["docker", "exec", name, "python3", "-c", script],
                                         config=config, timeout=30).stdout)
    if retry_policy is not None:
        applied["compaction_retry_guard"] = {"policy": retry_policy,
            "resumed_agent_loop_keeps_wait_alive": True, "queued_compaction_events_drained": True,
            "native_task_timeout_unchanged": True, "native_summarizer_unchanged": True,
            "model_request_unchanged": True}
    if policy in {SLACK_DRAFT_LOOP_POLICY, SOCIAL_LOOP_POLICY, SOCIAL_REDIRECT_LOOP_POLICY}:
        applied["successful_receipt_hash"] = {
            "endpoint": "POST http://{localhost,127.0.0.1}:9110/slack/drafts/save",
            "success": "draft_saved with an exact echoed inline JSON payload",
            "omitted_receipt_fields": ["draft.timestamp"], "other_fields_preserved": True,
            "command_scope": "single literal curl; optional single numeric sleep prefix"}
    if policy in {SOCIAL_LOOP_POLICY, SOCIAL_REDIRECT_LOOP_POLICY}:
        applied["successful_send_receipt_hash"] = {
            "endpoint": "POST http://{localhost,127.0.0.1}:9110/slack/send",
            "success": "sent with an exact echoed literal payload",
            "omitted_receipt_fields": ["message.timestamp"], "new_reply_preserved": True,
            "ignored_output": "strict curl progress header and numeric rows only",
            "command_scope": "literal curl or fixed json.dumps + subprocess.run curl template"}
        applied["unknown_tool_stop"] = {"consecutive_identical_failures": UNKNOWN_TOOL_REPEAT_LIMIT,
            "key": "exact unknown tool name, arguments and native error", "content_unchanged": True}
        if policy == SOCIAL_REDIRECT_LOOP_POLICY:
            applied["successful_send_receipt_hash"]["trailing_stderr_redirect"] = "optional unquoted 2>&1; hash parsing only"
    after = json.loads(environment._run(["docker", "inspect", name], config=config, timeout=15).stdout)[0]
    if any(before.get(key) != after.get(key) for key in ("Id", "Image", "Created", "Name")):
        raise RuntimeError("Native loop adapter container identity changed")
    return {**applied, "settings": settings, "container_name": name, "container_id": before["Id"],
            "container_image_id": before["Image"], "container_created": before["Created"],
            "scope": "Exact fresh container layer; no image commit or global mutation"}


def apply_local_qwen_usage_accounting(name, config):
    """Correct inclusive vLLM usage only in a local Qwen native Evolver layer."""
    from scripts.wildclawbench import environment
    upstream = urlparse(str(config.get("model_base_url", "")))
    if (not name.startswith("sharedskill-evolve-") or config.get("model_id") != "Qwen3.8-27B"
            or config.get("native_compaction_guard") not in {POLICY, EVENT_QUEUE_POLICY}
            or upstream.scheme != "http" or upstream.hostname not in {"127.0.0.1", "localhost", "::1"}
            or upstream.username is not None or upstream.password is not None):
        return None
    if not re.fullmatch(r"sharedskill-evolve-[0-9a-f]{16}", name):
        raise ValueError("Local usage adapter requires an exact experiment-owned Evolver name")
    before = json.loads(environment._run(["docker", "inspect", name], config=config, timeout=15).stdout)[0]
    if (before.get("Name") != "/" + name or before.get("State", {}).get("Running") is not True
            or not config.get("task_image_id") or before.get("Image") != config["task_image_id"]):
        raise ValueError("Local usage container differs from its frozen task image or identity")
    contract = {"policy": LOCAL_QWEN_USAGE_POLICY, "version": PACKAGE_VERSION, "sdk_version": "0.57.1",
        "source": LOCAL_QWEN_USAGE_SOURCE, "before_sha256": LOCAL_QWEN_USAGE_BEFORE_SHA256,
        "after_sha256": LOCAL_QWEN_USAGE_AFTER_SHA256, "replacements": LOCAL_QWEN_USAGE_PATCHES}
    script = "CONTRACT=" + repr(contract) + "\n" + _LOCAL_QWEN_USAGE_SCRIPT
    applied = json.loads(environment._run(["docker", "exec", name, "python3", "-c", script],
                                         config=config, timeout=30).stdout)
    after = json.loads(environment._run(["docker", "inspect", name], config=config, timeout=15).stdout)[0]
    if any(before.get(key) != after.get(key) for key in ("Id", "Image", "Created", "Name")):
        raise RuntimeError("Local usage adapter container identity changed")
    return {**applied, "container_id": before["Id"], "container_image_id": before["Image"],
            "container_created": before["Created"], "scope": "Exact local Qwen native Evolver layer"}


def apply_native_compaction_guard(name, config):
    from scripts.wildclawbench import environment
    policy = config.get("native_compaction_guard")
    if policy not in {POLICY, EVENT_QUEUE_POLICY}:
        raise ValueError("Unknown native compaction guard policy")
    if not re.fullmatch(r"sharedskill-(?:task|evolve)-[0-9a-f]{16}", name):
        raise ValueError("Compaction adapter requires an exact experiment-owned container name")
    before = json.loads(environment._run(["docker", "inspect", name], config=config, timeout=15).stdout)[0]
    if (before.get("Name") != "/" + name or before.get("State", {}).get("Running") is not True
            or not config.get("task_image_id") or before.get("Image") != config["task_image_id"]):
        raise ValueError("Compaction container differs from its frozen task image or identity")
    contract = {"policy": policy, "version": PACKAGE_VERSION, "source": SOURCE,
        "before_sha256": BEFORE_SHA256, "after_sha256": AFTER_SHA256,
        "before": BEFORE, "after": AFTER}
    if policy == EVENT_QUEUE_POLICY:
        contract["sdk_event_queue"] = {"source": SDK_SOURCE, "version": "0.57.1",
            "before_sha256": SDK_BEFORE_SHA256, "after_sha256": SDK_AFTER_SHA256,
            "before": SDK_BEFORE, "after": SDK_AFTER}
    script = "CONTRACT=" + repr(contract) + "\n" + r'''
import hashlib,json,os
from pathlib import Path
package=Path('/usr/lib/node_modules/openclaw/package.json')
if json.loads(package.read_text())['version']!=CONTRACT['version']:
    raise RuntimeError('Unexpected installed OpenClaw version; refusing compaction adaptation')
path=Path(CONTRACT['source'])
if path.is_symlink():raise RuntimeError('Unexpected native compaction source symlink')
raw=path.read_bytes();old=CONTRACT['before'].encode();new=CONTRACT['after'].encode()
if hashlib.sha256(raw).hexdigest()!=CONTRACT['before_sha256'] or raw.count(old)!=1:
    raise RuntimeError('Unexpected native compaction source bytes; refusing adaptation')
updated=raw.replace(old,new)
if hashlib.sha256(updated).hexdigest()!=CONTRACT['after_sha256']:
    raise RuntimeError('Native compaction patch hash differs from frozen contract')
sdk=CONTRACT.get('sdk_event_queue')
if sdk:
    sdkpath=Path(sdk['source'])
    sdkpackage=sdkpath.parents[2]/'package.json'
    if sdkpath.is_symlink() or json.loads(sdkpackage.read_text())['version']!=sdk['version']:
        raise RuntimeError('Unexpected native SDK identity; refusing event queue adaptation')
    sdkraw=sdkpath.read_bytes();sdkold=sdk['before'].encode();sdknew=sdk['after'].encode()
    if hashlib.sha256(sdkraw).hexdigest()!=sdk['before_sha256'] or sdkraw.count(sdkold)!=1:
        raise RuntimeError('Unexpected native SDK bytes; refusing event queue adaptation')
    sdkupdated=sdkraw.replace(sdkold,sdknew)
    if hashlib.sha256(sdkupdated).hexdigest()!=sdk['after_sha256']:
        raise RuntimeError('Native SDK event queue patch hash differs from frozen contract')
mode=path.stat().st_mode
path.write_bytes(updated);os.chmod(path,mode)
if hashlib.sha256(path.read_bytes()).hexdigest()!=CONTRACT['after_sha256']:
    raise RuntimeError('Native compaction adaptation did not persist exact bytes')
if sdk:
    sdkmode=sdkpath.stat().st_mode
    sdkpath.write_bytes(sdkupdated);os.chmod(sdkpath,sdkmode)
    if hashlib.sha256(sdkpath.read_bytes()).hexdigest()!=sdk['after_sha256']:
        raise RuntimeError('Native SDK event queue adaptation did not persist exact bytes')
    sdk.update(original_mode=sdkmode,patched_mode=sdkpath.stat().st_mode)
print(json.dumps({**CONTRACT,'original_mode':mode,'patched_mode':path.stat().st_mode,
 'global_image_unchanged':True,'session_bytes_not_modified':True,
 'native_summarizer_unchanged':True,'history_truncation':False}))
'''
    applied = json.loads(environment._run(["docker", "exec", name, "python3", "-c", script],
                                         config=config, timeout=30).stdout)
    after = json.loads(environment._run(["docker", "inspect", name], config=config, timeout=15).stdout)[0]
    if any(before.get(key) != after.get(key) for key in ("Id", "Image", "Created", "Name")):
        raise RuntimeError("Native compaction adapter container identity changed")
    usage = apply_local_qwen_usage_accounting(name, config)
    if usage is not None:
        applied["local_usage_accounting"] = usage
    return {**applied, "container_name": name, "container_id": before["Id"],
            "container_image_id": before["Image"], "container_created": before["Created"],
            "scope": "Exact fresh container layer created by this execution; no image commit or global mutation"}
