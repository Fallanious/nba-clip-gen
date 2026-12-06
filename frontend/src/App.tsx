import { useState, useEffect, useCallback, useRef } from 'react';
import { fetchVideos, fetchPlayByPlay, fetchTimestamps, fetchJobs } from './api';
import type { Video, PlayByPlayFile, TimestampFile, ProcessJob } from './types';
import { latestUpload } from './uploadStatus';
import DailyGames from './components/DailyGames';
import './styles/daily.css';
import DownloadVideo from './components/DownloadVideo';
import ScrapePlayByPlay from './components/ScrapePlayByPlay';
import MatchTimestamps from './components/MatchTimestamps';
import EditLabels from './components/EditLabels';
import GenerateClips from './components/GenerateClips';
import Processes from './components/Processes';
import UploadGame from './components/UploadGame';

const steps = ['Game data', 'Match plays', 'Review', 'Generate'];

export default function App() {
  const [videos, setVideos] = useState<Video[]>([]);
  const [pbpFiles, setPbpFiles] = useState<PlayByPlayFile[]>([]);
  const [timestampFiles, setTimestampFiles] = useState<TimestampFile[]>([]);
  const [view, setView] = useState<'splice' | 'upload' | 'processes'>('splice');
  const [video, setVideo] = useState('');
  const [manualPbp, setManualPbp] = useState<string | null>(null);
  const parsed = videos.find(file => file.path === video)?.parsed;
  const expected = parsed && `playbyplay/${parsed.expected_pbp}`;
  const pbp = manualPbp ?? pbpFiles.find(file => file.path === expected)?.path ?? '';
  const [timestamps, setTimestamps] = useState('');
  const chooseVideo = (path: string) => {
    setVideo(path);
    setTimestamps('');
    setManualPbp(null);
  };
  const chooseTimestamps = (path: string) => {
    const source = timestampFiles.find(file => file.path === path)?.video;
    if (source && source !== video) chooseVideo(source);
    setTimestamps(path);
  };
  const useFetchedGame = useCallback((file: PlayByPlayFile, files: PlayByPlayFile[]) => {
    setPbpFiles(files);
    if (video && (!expected || file.path === expected)) {
      setManualPbp(file.path);
    } else if (!video) {
      const candidates = videos.filter(v => v.parsed?.expected_pbp === file.name);
      if (candidates.length === 1) setVideo(candidates[0].path);
      setManualPbp(file.path);
    }
  }, [video, videos, expected]);
  const [step, setStep] = useState(0);
  const [jobs, setJobs] = useState<ProcessJob[]>([]);
  const upload = latestUpload(jobs, videos.find(v => v.path === video)?.name);
  const seenJobs = useRef<Record<string, string>>({});
  const loadVideos = useCallback(() => fetchVideos().then(setVideos), []);
  const loadPBP = useCallback(() => fetchPlayByPlay().then(setPbpFiles), []);
  const loadTimestamps = useCallback(() => fetchTimestamps().then(setTimestampFiles), []);
  const refreshJobs = useCallback(async () => {
    const list = await fetchJobs();
    setJobs(list);
    let finishedMatch = false;
    let finishedDownload = false;
    for (const job of list) {
      const prev = seenJobs.current[job.id];
      seenJobs.current[job.id] = job.status;
      const justFinished = prev !== 'completed' && job.status === 'completed';
      if (justFinished && job.kind === 'Match timestamps') finishedMatch = true;
      if (justFinished && job.kind === 'Download') finishedDownload = true;
    }
    if (finishedMatch) await loadTimestamps();
    if (finishedDownload) await loadVideos();
  }, [loadTimestamps, loadVideos]);

  useEffect(() => {
    void Promise.all([loadVideos(), loadPBP(), loadTimestamps()]).catch(() => { });
  }, [loadVideos, loadPBP, loadTimestamps]);

  useEffect(() => {
    let stop = false;
    const tick = async () => {
      try {
        if (!stop) await refreshJobs();
      } catch { /* backend may be restarting */ }
    };
    void tick();
    const id = window.setInterval(() => void tick(), 3000);
    return () => { stop = true; window.clearInterval(id); };
  }, [refreshJobs]);

  return <div className="app-shell">
    <aside className="sidebar"><a className="brand" href="/">CLIP<span>FILM ROOM</span></a><nav className="side-nav" aria-label="Workspace"><button className={view === 'splice' ? 'nav-selected' : 'nav-item'} onClick={() => { setStep(0); setView('splice'); }}>{view === 'splice' ? '▸ ' : ''}Splice</button><button className={view === 'upload' ? 'nav-selected' : 'nav-item'} onClick={() => setView('upload')}>{view === 'upload' ? '▸ ' : ''}Upload/Download</button><button className={view === 'processes' ? 'nav-selected' : 'nav-item'} onClick={() => setView('processes')}>{view === 'processes' ? '▸ ' : ''}Processes{jobs.some(job => job.status === 'running') ? ` (${jobs.filter(job => job.status === 'running').length})` : ''}</button></nav><p className="local-note">YOUR LOCAL WORKSPACE</p></aside>
    <main>
      <div hidden={view !== 'splice'}>
        <DailyGames jobs={jobs} videos={videos} refresh={() => void refreshJobs()} open={path => {
          chooseVideo(path);
          const name = videos.find(v => v.path === path)?.parsed?.expected_pbp;
          setStep(pbpFiles.some(f => f.path === 'playbyplay/' + name && f.size > 2) ? 1 : 0);
          document.querySelector('.steps')?.scrollIntoView();
        }} />
      </div>
      {view === 'splice' && <>
        <header><div><p className="eyebrow">FROM FOOTAGE TO CLIPS</p><h1>Splice</h1><p>Match the play-by-play, then cut local clips.</p></div></header>
        <nav className="steps" aria-label="Clip generation">{steps.map((s, i) => <button aria-current={step === i ? 'step' : undefined} className={step === i ? 'selected' : 'quiet'} onClick={() => setStep(i)} key={s}>{i + 1}. {s}</button>)}</nav>
        {upload && <p role="status">Film upload {upload.status}. {upload.error} <button className="quiet" onClick={() => setView('processes')}>View processes</button></p>}
        <div hidden={step !== 0}><ScrapePlayByPlay pbpFiles={pbpFiles} videos={videos} video={video} chooseVideo={chooseVideo} onComplete={useFetchedGame} /></div>
        <div hidden={step !== 1}><MatchTimestamps key={video} video={video} chooseVideo={chooseVideo} pbp={pbp} setPbp={setManualPbp} videos={videos} pbpFiles={pbpFiles.filter(file => expected ? file.path === expected : file.path.startsWith("playbyplay/nba/"))} onRefreshVideos={loadVideos} onRefreshPBP={loadPBP} /></div>
        <div hidden={step !== 2}><EditLabels key={timestamps} selectedFile={timestamps} chooseFile={chooseTimestamps} timestampFiles={timestampFiles} onRefreshTimestamps={loadTimestamps} /></div>
        <div hidden={step !== 3}><GenerateClips timestamps={timestamps} chooseFile={chooseTimestamps} video={video} chooseVideo={chooseVideo} videos={videos} timestampFiles={timestampFiles} onRefreshTimestamps={loadTimestamps} /><p className="step-note">Clips are saved for each player. Open Eye Test to watch them.</p></div>
        <div className="wizard-footer"><button className="quiet" disabled={step === 0} onClick={() => setStep(step - 1)}>Back</button>{step < 3 ? <button onClick={() => setStep(step + 1)}>Continue</button> : <a href={import.meta.env.VITE_EYE_TEST_URL || "http://localhost:5174"}>Open Eye Test ↗</a>}</div>
      </>}
      {view === 'upload' && <>
        <header><div><p className="eyebrow">STORE THE GAME</p><h1>Upload/Download</h1><p>Download a broadcast into the film folder, or send a local file to the private bucket. Downloads target 200 MB using H.264 in MP4. Uploads preserve the original file, including its video and audio.</p></div></header>
        <DownloadVideo onStarted={() => void refreshJobs()} />
        <UploadGame videos={videos} onStarted={() => void refreshJobs()} />
      </>}
      {view === 'processes' && <Processes jobs={jobs} onChanged={() => void refreshJobs()} />}
    </main>
  </div>;
}
