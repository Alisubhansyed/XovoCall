"use client";

import Script from "next/script";
import { useEffect, useRef, useState } from "react";
import "./demo.css";

declare global { interface Window { LivekitClient: any } }

export default function DemoPage(){
  const room=useRef<any>(null); const audio=useRef<Set<HTMLMediaElement>>(new Set()); const timer=useRef<ReturnType<typeof setInterval>|null>(null);
  const [sdkReady,setSdkReady]=useState(false),[connected,setConnected]=useState(false),[busy,setBusy]=useState(false),[needsAudio,setNeedsAudio]=useState(false),[status,setStatus]=useState("Click to start a live voice demo");
  const [bars,setBars]=useState([8,14,20,14,8]);
  useEffect(()=>()=>{if(timer.current)clearInterval(timer.current);room.current?.disconnect();audio.current.forEach(element=>element.remove())},[]);

  async function enableAudio(){try{await room.current?.startAudio();setNeedsAudio(false)}catch{setStatus("Browser blocked audio. Allow sound for this site and try again.")}}
  async function start(){setBusy(true);setStatus("Connecting…");try{if(!sdkReady)throw new Error("Voice client is still loading");const response=await fetch(`/api/demo-token${location.search}`);const data=await response.json();if(!response.ok||data.error)throw new Error(data.error||"Unable to create demo session");const LK=window.LivekitClient;const active=new LK.Room();room.current=active;active.on(LK.RoomEvent.TrackSubscribed,(track:any)=>{if(track.kind!==LK.Track.Kind.Audio)return;const element=track.attach() as HTMLMediaElement;element.autoplay=true;audio.current.add(element);document.body.appendChild(element);element.play().catch(()=>setNeedsAudio(true))});active.on(LK.RoomEvent.TrackUnsubscribed,(track:any)=>track.detach().forEach((element:HTMLMediaElement)=>{audio.current.delete(element);element.remove()}));active.on(LK.RoomEvent.AudioPlaybackStatusChanged,()=>setNeedsAudio(!active.canPlaybackAudio));await active.connect(data.url,data.token,{autoSubscribe:true});await enableAudio();await active.localParticipant.setMicrophoneEnabled(true);setConnected(true);setStatus("Connected — speak now!");timer.current=setInterval(()=>setBars(Array.from({length:5},()=>4+Math.random()*24)),150)}catch(error){setStatus(error instanceof Error?`Unable to connect — ${error.message}`:"Unable to connect")}finally{setBusy(false)}}
  async function end(){if(timer.current)clearInterval(timer.current);await room.current?.disconnect();room.current=null;audio.current.forEach(element=>element.remove());audio.current.clear();setConnected(false);setNeedsAudio(false);setStatus("Call ended. Click to start again.")}

  return <main className="demoPage"><Script src="https://cdn.jsdelivr.net/npm/livekit-client/dist/livekit-client.umd.min.js" strategy="afterInteractive" onLoad={()=>setSdkReady(true)}/><section className="demoCard"><div className="demoAvatar"><svg viewBox="0 0 24 24"><rect x="9" y="3" width="6" height="12" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3M8 21h8"/></svg></div><h1>Talk to Aryan</h1><p>AI-powered multilingual consultant · RapidX AI</p>{!connected?<button className="demoStart" disabled={busy||!sdkReady} onClick={start}>☎ {busy?"Connecting…":sdkReady?"Start Demo Call":"Loading voice client…"}</button>:<button className="demoEnd" onClick={end}>End Call</button>}{needsAudio&&<button className="demoAudio" onClick={enableAudio}>Enable Audio</button>}<div className="demoStatus">{connected&&<span/>}{status}</div>{connected&&<div className="voiceBars">{bars.map((height,index)=><i key={index} style={{height}}/>)}</div>}</section></main>
}
