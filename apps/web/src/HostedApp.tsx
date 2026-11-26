import { useEffect, useState } from "react";
import { BenchmarkPanel } from "./BenchmarkPanel";

export type BrowserSession = { issuer: string; subject: string; csrf_token: string };
type Project = { id: string; name: string; role: string };
type Credential = {id:string; scope:string; expires_at:string; revoked_at:string|null; rotated_from?:string};

export function HostedApp({ session, onExpired }: { session: BrowserSession; onExpired: () => void }) {
  const [projects,setProjects] = useState<Project[]>([]);
  const [projectId,setProjectId] = useState("");
  const [name,setName] = useState("");
  const [projectKey,setProjectKey] = useState("");
  const [issued,setIssued] = useState("");
  const [credentials,setCredentials] = useState<Credential[]>([]);
  const [error,setError] = useState("");
  async function request<T>(path:string, init?:RequestInit):Promise<T> {
    const headers = new Headers(init?.headers);
    if (init?.method && init.method !== "GET") headers.set("X-AgentProof-CSRF",session.csrf_token);
    if (init?.body) headers.set("Content-Type","application/json");
    const response = await fetch("/api/v2"+path,{...init,headers,cache:"no-store"});
    if (response.status===401) onExpired();
    const body = await response.json();
    if (!response.ok) throw new Error(body.error || `Request failed (${response.status})`);
    return body;
  }
  useEffect(()=>{
    let active=true;
    void request<Project[]>("/projects").then(value=>{if(active) setProjects(value)}).catch(e=>{if(active)setError(String(e))});
    return ()=>{active=false};
  },[session.subject]);
  useEffect(()=>{
    if(!projectId || projects.find(p=>p.id===projectId)?.role!=="owner") {setCredentials([]);return}
    let active=true;
    void request<Credential[]>(`/projects/${projectId}/credentials`).then(value=>{if(active)setCredentials(value)}).catch(e=>{if(active)setError(String(e))});
    return ()=>{active=false};
  },[projectId,projects]);
  async function createProject() {
    setError("");
    try {
      const created=await request<Project>("/projects",{method:"POST",body:JSON.stringify({name})});
      setProjects(current=>[created,...current]); setProjectId(created.id); setName(""); setIssued(""); setProjectKey("");
    } catch(e) { setError(String(e)); }
  }
  async function issueKey() {
    setError("");
    try {
      const value=await request<{credential:string}>(`/projects/${projectId}/credentials`,{method:"POST",body:JSON.stringify({scope:"agent:session",expires_in_seconds:3600})});
      setIssued(value.credential); setProjectKey(value.credential);
      setCredentials(await request<Credential[]>(`/projects/${projectId}/credentials`));
    } catch(e) { setError(String(e)); }
  }
  async function changeKey(id:string, action:"revoke"|"rotate") {
    setError("");
    try {
      if(action==="revoke") await request(`/projects/${projectId}/credentials/${id}`,{method:"DELETE"});
      else {
        const replacement=await request<{credential:string}>(`/projects/${projectId}/credentials/${id}/rotate`,{method:"POST",body:JSON.stringify({scope:"agent:session",expires_in_seconds:3600})});
        setIssued(replacement.credential);setProjectKey(replacement.credential);
      }
      setCredentials(await request<Credential[]>(`/projects/${projectId}/credentials`));
    } catch(e) {setError(String(e))}
  }
  async function logout() {
    try {
      const response=await fetch("/auth/logout",{method:"POST",headers:{"X-AgentProof-CSRF":session.csrf_token},cache:"no-store"});
      if(!response.ok) throw new Error("Logout unavailable; try again.");
      setProjectKey(""); setIssued(""); onExpired();
    } catch(e) {setError(String(e))}
  }
  return <main className="benchmark">
    <section className="panel scenario">
      <div className="section-label">HOSTED PROJECT</div>
      <h1>AgentProof</h1>
      <p>Signed in as {session.subject}</p>
      <button onClick={logout}>Log out</button>
      <label htmlFor="hosted-project">Project</label>
      <select id="hosted-project" value={projectId} onChange={e=>{setProjectId(e.target.value);setProjectKey("");setIssued("")}}>
        <option value="">Select a project</option>
        {projects.map(p=><option key={p.id} value={p.id}>{p.name} · {p.role}</option>)}
      </select>
      <label htmlFor="project-name">New project</label>
      <input id="project-name" value={name} onChange={e=>setName(e.target.value)} maxLength={120}/>
      <button onClick={createProject} disabled={!name.trim()}>Create project</button>
      {projectId && <>
        <p>Project agent keys allow an independent agent to start a trial session. Store the key privately; it appears only once.</p>
        {projects.find(p=>p.id===projectId)?.role==="owner" && <button onClick={issueKey}>Issue one-hour agent key</button>}
        {issued && <p>New key (copy now): <code>{issued}</code> <button onClick={()=>setIssued("")}>Hide key</button></p>}
        <label htmlFor="project-key">Agent key for session issuance</label>
        <input id="project-key" type="password" autoComplete="off" value={projectKey} onChange={e=>setProjectKey(e.target.value)} />
        {credentials.length>0 && <><h2>Agent keys</h2><ul>{credentials.map(item=><li key={item.id}>
          <code>{item.id.slice(0,8)}</code> · {item.scope} · expires {new Date(item.expires_at).toLocaleString()} · {item.revoked_at ? "revoked" : "active"}
          {!item.revoked_at && <><button onClick={()=>changeKey(item.id,"rotate")}>Rotate</button><button onClick={()=>changeKey(item.id,"revoke")}>Revoke</button></>}
        </li>)}</ul></>}
      </>}
      {error && <p role="alert">{error}</p>}
    </section>
    {projectId ? <BenchmarkPanel key={projectId} hosted projectId={projectId} csrfToken={session.csrf_token} projectKey={projectKey}/> : <p>Select or create a project to start.</p>}
  </main>;
}
