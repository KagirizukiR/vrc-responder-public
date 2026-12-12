// るる音声ノード: Actions上でVC join+発話再生。複数ファイルは1joinで順次再生(キュー)。
// ファイルが未生成なら待つので、VC joinとTTS合成を並行できる。
import { existsSync, statSync } from "node:fs";
import { Client, GatewayIntentBits } from "discord.js";
import { joinVoiceChannel, createAudioPlayer, createAudioResource,
  VoiceConnectionStatus, AudioPlayerStatus, entersState } from "@discordjs/voice";

const GUILD = process.env.RURU_VOICE_GUILD_ID;
const CHANNEL = process.env.RURU_VOICE_CHANNEL_ID;
const FILES = process.argv.slice(2);
const t0 = Date.now();
const log = (m) => console.log(`[+${Date.now() - t0}ms] ${m}`);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function waitFile(path, timeoutMs = 120_000) {
  const start = Date.now();
  let lastSize = -1;
  while (Date.now() - start < timeoutMs) {
    if (existsSync(path)) {
      const size = statSync(path).size;
      if (size > 0 && size === lastSize) return; // 書込完了(サイズ安定)
      lastSize = size;
    }
    await sleep(100);
  }
  throw new Error(`timeout waiting for ${path}`);
}

const client = new Client({ intents: [GatewayIntentBits.Guilds, GatewayIntentBits.GuildVoiceStates] });
await client.login(process.env.DISCORD_BOT_TOKEN);
await new Promise((r) => client.once("clientReady", r));
log(`login ok as ${client.user.tag}`);
const guild = client.guilds.cache.get(GUILD) ?? await client.guilds.fetch(GUILD);
const conn = joinVoiceChannel({ channelId: CHANNEL, guildId: GUILD,
  adapterCreator: guild.voiceAdapterCreator, selfDeaf: true, selfMute: false });
conn.on("error", (e) => log(`conn error ${e.message}`));
conn.on("stateChange", (o,n) => log(`conn ${o.status} -> ${n.status}`));
conn.on("debug", (m) => log(`debug ${m}`));
await entersState(conn, VoiceConnectionStatus.Ready, 60_000);
log("VOICE READY");
const player = createAudioPlayer();
player.on("error", (e) => { console.error("player error", e); process.exitCode = 1; });
conn.subscribe(player);
for (const file of FILES) {
  await waitFile(file);
  log(`playing ${file}`);
  player.play(createAudioResource(file));
  await entersState(player, AudioPlayerStatus.Playing, 15_000);
  log("PLAYING");
  await entersState(player, AudioPlayerStatus.Idle, 120_000);
  log("PLAYBACK DONE");
}
conn.destroy();
await client.destroy();
log("done");
