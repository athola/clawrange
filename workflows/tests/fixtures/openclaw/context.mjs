// Prints context-<version>.json: what OpenClaw really puts around a message.
// Every text comes from OpenClaw's own functions; the messages are invented.
// Run it in the container after an image bump, then run
// workflows/tests/test_openclaw_envelope.py:
//   docker exec -i msp-openclaw sh -c 'cat > /tmp/c.mjs && node /tmp/c.mjs; rm /tmp/c.mjs' < context.mjs
// The dist file and export names are those of 2026.11.6 and change per build.
const m = await import("/app/dist/inbound-meta-BGMHsCVc.mjs");
const base={ChatType:"direct",OriginatingChannel:"telegram",Provider:"telegram",Surface:"telegram",OriginatingTo:"telegram:1",MessageSid:"42",SenderId:"7",SenderName:"Al",Timestamp:1798600000000};
const L="[ledger]\n\n*December*\nincome acme $450.00\n";
const C={
 plain:{}, reply:{ReplyToId:"41",ReplyToBody:L,ReplyToSender:"bot"},
 quote:{ReplyToId:"41",ReplyToBody:L,ReplyToQuoteText:"income acme $450.00",ReplyToIsQuote:true,ReplyToSender:"bot"},
 chain:{ReplyToId:"41",ReplyToBody:L,ReplyChain:[{messageId:"41",sender:"bot",body:L},{messageId:"40",sender:"Al",body:"/ledger month"}]},
 chain_only:{ReplyToId:"41",ReplyChain:[{messageId:"41",sender:"bot",body:L}]},
 window:{ReplyToId:"41",ReplyToBody:L,ChannelStructuredContext:[{type:"chat_window",label:"Chat window",payload:{order:"chronological",relation:"around_reply_target",messages:[{message_id:"40",sender:"Al",timestamp_ms:1798599000000,body:"/ledger month"},{message_id:"41",sender:"bot",timestamp_ms:1798599001000,body:L,is_reply_target:true}]}}]},
 history:{ChannelStructuredContext:[{type:"chat_window",label:"Conversation context",payload:{order:"chronological",relation:"selected_for_current_message",messages:[{message_id:"41",sender:"bot",timestamp_ms:1798599001000,body:L}]}}]},
};
const out={};
for(const [k,v] of Object.entries(C)){const e={...base,...v};const p=m.n(e);const j=m.a(e)??"\n\n";out[k]=p+j;}


const summaries = await import("/app/dist/compaction-Cxkme19n.mjs");
const messages = await import("/app/dist/messages-MSizso-z.mjs");
const say = (role, text) => ({ role, content: [{ type: "text", text }], timestamp: 0 });

// The summary OpenClaw stores when it cannot make one, and replays each turn.
const asked = say("user", out.reply + "what is this?");
const stored = summaries.s({
  messagesToSummarize: [], turnPrefixMessages: [asked], isSplitTurn: true,
  latestUnresolvedUserRequest: out.plain + "/ledger add 450 income acme",
  fileOps: { read: new Set(), written: new Set(), edited: new Set() },
  settings: {}, firstKeptEntryId: "1", tokensBefore: 1,
});
if (!stored.ok) throw stored.error;
const summary = stored.value.summary;
out.stored = messages.o([messages.c(summary, 1, "2026-12-30T03:00:00Z")])[0].content[0].text;

// The request it sends to have a session summarized.
let sent;
await summaries.d([
  say("user", out.plain + "what is a ledger?"), say("assistant", "A book of accounts."),
  say("user", out.plain + "/ledger add 450 income acme"), say("assistant", L),
  say("user", out.reply + "what is this?"), say("assistant", "I cannot see it."),
  say("user", "thanks"),
], { maxTokens: 4000, contextWindow: 200000, api: "openai-completions" }, 16384, "k", {}, undefined,
undefined, summary, undefined, (_model, context) => { sent = context; throw new Error("captured"); }, {},
).catch(() => {});
out.summary = sent.messages[0].content[0].text;

// A message that got no answer, put in front of the next one.
const attempt = await import("/app/dist/attempt-prompt-helpers-CdWNYyB-.mjs");
const earlier = (kind) => attempt.r({
  prompt: out.plain + "NEW MESSAGE",
  leafMessage: { ...say("user", out.plain + "OLD MESSAGE"), ...(kind && { provenance: { kind } }) },
}).prompt;
out.unanswered = earlier();
out.unanswered_internal = earlier("internal_system");
console.log(JSON.stringify(out, null, 1));
