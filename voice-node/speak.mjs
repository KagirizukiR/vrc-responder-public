// るる音声ノード実証: Actions上でVC join+発話再生(UDPメディア)を確認する
import { Client, GatewayIntentBits } from "discord.js";
import { joinVoiceChannel, createAudioPlayer, createAudioResource,
  VoiceConnectionStatus, AudioPlayerStatus, entersState } from "@discordjs/voice";

const GUILD = process.env.RURU_VOICE_GUILD_ID;
const CHANNEL = process.env.RURU_VOICE_CHANNEL_ID;
const WAV = process.argv[2];
const t0 = Date.now();
const log = (m) => console.log(`[+${Date.now() - t0}ms] ${m}`);

const client = new Client({ intents: [GatewayIntentBits.Guilds, GatewayIntentBits.GuildVoiceStates] });
await client.login(process.env.DISCORD_BOT_TOKEN);
await new Promise((r) => client.once("ready", r));
log(`login ok as ${client.user.tag}`);
const guild = client.guilds.cache.get(GUILD) ?? await client.guilds.fetch(GUILD);
const conn = joinVoiceChannel({ channelId: CHANNEL, guildId: GUILD,
  adapterCreator: guild.voiceAdapterCreator, selfDeaf: true, selfMute: false });
conn.on("stateChange", (o, n) => log(`conn ${o.status} -> ${n.status}`));
conn.on("debug", (m) => log(`debug ${m}`));
conn.on("error", (e) => log(`conn error ${e.message}`));
await entersState(conn, VoiceConnectionStatus.Ready, 60_000);
log("VOICE READY (UDP discovery + encryption handshake ok)");
const player = createAudioPlayer();
player.on("stateChange", (o, n) => log(`player ${o.status} -> ${n.status}`));
player.on("error", (e) => { console.error("player error", e); process.exitCode = 1; });
conn.subscribe(player);
player.play(createAudioResource(WAV));
await entersState(player, AudioPlayerStatus.Playing, 15_000);
log("PLAYING");
await entersState(player, AudioPlayerStatus.Idle, 60_000);
log("PLAYBACK DONE");
conn.destroy();
await client.destroy();
log("done");
