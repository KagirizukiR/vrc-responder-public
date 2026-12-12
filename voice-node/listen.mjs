// るるVC聴取(Actions単発): 話者別opus→wav+meta。人間+媒体船員のみ、他bot無視。
import { mkdirSync, writeFileSync } from "node:fs";
import { Client, GatewayIntentBits } from "discord.js";
import { joinVoiceChannel, EndBehaviorType, VoiceConnectionStatus, entersState } from "@discordjs/voice";
import prism from "prism-media";
const GUILD=process.env.RURU_VOICE_GUILD_ID, CHANNEL=process.env.RURU_VOICE_CHANNEL_ID;
const ROLE=process.env.RURU_ML_CREW_ROLE_ID, OUT=process.argv[2]||"/tmp/voice_inbox";
const SECONDS=Math.min(900, Math.max(30, Number(process.argv[3])||240));
mkdirSync(OUT,{recursive:true});
const t0=Date.now(), log=m=>console.log(`[+${Date.now()-t0}ms] ${m}`);
const client=new Client({intents:[GatewayIntentBits.Guilds,GatewayIntentBits.GuildVoiceStates,GatewayIntentBits.GuildMembers]});
await client.login(process.env.DISCORD_BOT_TOKEN);
await new Promise(r=>client.once("clientReady",r));
log(`login ok as ${client.user.tag}`);
const guild=await client.guilds.fetch(GUILD);
await guild.members.fetch().catch(e=>log(`members fetch ${e.message}`));
const kind=id=>{const m=guild.members.cache.get(id); if(!m) return "unknown";
  if(id===client.user.id) return "self";
  if(!m.user.bot) return "human";
  return m.roles.cache.has(ROLE)?"ml_crew":"bot";};
const conn=joinVoiceChannel({channelId:CHANNEL,guildId:GUILD,adapterCreator:guild.voiceAdapterCreator,selfDeaf:false,selfMute:true});
conn.on("error",e=>log(`conn error ${e.message}`));
await entersState(conn,VoiceConnectionStatus.Ready,60000);
log("VOICE READY listening");
function wavHeader(n){const h=Buffer.alloc(44);h.write("RIFF",0);h.writeUInt32LE(36+n,4);
  h.write("WAVEfmt ",8);h.writeUInt32LE(16,16);h.writeUInt16LE(1,20);h.writeUInt16LE(2,22);
  h.writeUInt32LE(48000,24);h.writeUInt32LE(192000,28);h.writeUInt16LE(4,32);h.writeUInt16LE(16,34);
  h.write("data",36);h.writeUInt32LE(n,40);return h;}
const active=new Set(); let utterances=0, skippedBot=0;
async function capture(userId){
  if(active.has(userId)) return;
  let k=kind(userId);
  if(k==="unknown"){await guild.members.fetch(userId).catch(()=>{}); k=kind(userId);}
  if(k!=="human"&&k!=="ml_crew"){skippedBot++; return;}
  active.add(userId);
  const started=new Date().toISOString(), stamp=started.replace(/[:.]/g,"-");
  const wav=`${OUT}/${stamp}-${userId}.wav`;
  const opus=conn.receiver.subscribe(userId,{end:{behavior:EndBehaviorType.AfterSilence,duration:1000}});
  const dec=new prism.opus.Decoder({rate:48000,channels:2,frameSize:960});
  const chunks=[]; dec.on("data",c=>chunks.push(c)); opus.on("error",()=>{}); dec.on("error",()=>{});
  opus.pipe(dec);
  dec.on("end",()=>{active.delete(userId); const pcm=Buffer.concat(chunks);
    if(pcm.length<48000) return;
    writeFileSync(wav,Buffer.concat([wavHeader(pcm.length),pcm]));
    const m=guild.members.cache.get(userId);
    writeFileSync(wav.replace(/\.wav$/,".json"),JSON.stringify({user_id:userId,
      user_name:m?.displayName||m?.user?.username||null,speaker_kind:k,channel_id:CHANNEL,
      started_at:started,wav}));
    utterances++; log(`utterance ${utterances} kind=${k}`);});
}
conn.receiver.speaking.on("start",capture);
await new Promise(r=>setTimeout(r,SECONDS*1000));
await new Promise(r=>setTimeout(r,2000));
log(JSON.stringify({listening:true,channel_id:CHANNEL,seconds:SECONDS,utterances,skipped_bot:skippedBot}));
conn.destroy(); await client.destroy();
