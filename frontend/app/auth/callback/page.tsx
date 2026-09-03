"use client";
import { useEffect, useState } from "react";
import "../../auth.css";
export default function CallbackPage(){
  const [message,setMessage]=useState("Please wait…");
  useEffect(()=>{const hash=new URLSearchParams(location.hash.slice(1));const query=new URLSearchParams(location.search);const access=hash.get("access_token")||query.get("access_token");const refresh=hash.get("refresh_token")||query.get("refresh_token");const type=hash.get("type")||query.get("type");if(!access||!refresh){setMessage("The recovery link is invalid or expired.");return;}fetch("/auth/session",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({access_token:access,refresh_token:refresh})}).then(response=>{if(!response.ok)throw new Error("Unable to verify session");location.replace(["recovery","invite"].includes(type||"")?"/reset-password":"/dashboard")}).catch(error=>setMessage(error.message));},[]);
  return <div className="authShell"><aside className="authBrand"><div className="brand"><span className="brandMark">RX</span>RapidX AI</div></aside><section className="authFormPanel"><main className="authCard"><div className="accentBar"/><h1>Verifying session</h1><p>{message}</p></main></section></div>
}
