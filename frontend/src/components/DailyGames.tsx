import { latestUpload } from '../uploadStatus';
import { useState } from 'react';
import { startUpload } from '../api';
import type { ProcessJob, Video } from '../types';
import DownloadVideo from './DownloadVideo';

type Game = { id: string; key: string; title: string; urls: string[]; search: string };
type Slate = { date: string; games: Game[]; warning: string };

export default function DailyGames({ videos, open, refresh, jobs }: {
  jobs: ProcessJob[]; videos: Video[]; open: (path: string) => void; refresh: () => void;
}) {
  const [date, setDate] = useState('');
  const [slate, setSlate] = useState<Slate>();
  const [index, select] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const game = slate?.games[index];
  const local = videos.filter(v => v.parsed?.bbref_id === game?.key && game);

  const [starting, setStarting] = useState(false);
  const [uploadError, setUploadError] = useState<{path: string; message: string}>();
  const uploading = local.some(v => jobs.some(j =>
    j.kind === 'Upload' && j.label === v.name && j.status === 'running'));

  async function uploadAndOpen(path: string) {
    setStarting(true);
    setUploadError(undefined);
    try {
      const result = await startUpload(path);
      if (result.error || !result.job_id) throw new Error(result.error || 'Upload did not start');
      refresh();
      open(path);
    } catch (err) {
      setUploadError({path, message: err instanceof Error ? err.message : 'Upload failed'});
    } finally {
      setStarting(false);
    }
  }

  async function load(day: string) {
    setBusy(true);
    setError('');
    try {
      const response = await fetch('/api/daily-games?date=' + encodeURIComponent(day));
      const data = await response.json();
      if (!response.ok) throw new Error(data.error);
      setSlate(data);
      setDate(data.date);
      select(0);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Schedule unavailable');
    } finally {
      setBusy(false);
    }
  }

  return <section className="daily">
    <h2>Daily games</h2>
    <div className="daily-row">
      <button disabled={busy || starting} onClick={() => load('')}>Find yesterday’s games</button>
      <input aria-label="Game date (Eastern)" type="date" value={date} onChange={e => setDate(e.target.value)} />
      <button className="quiet" disabled={busy || starting || !date} onClick={() => load(date)}>Load date</button>
    </div>
    {busy && <p role="status">Checking final scores and recent NBA uploads…</p>}
    {error && <p role="alert">{error}</p>}
    {slate && <p>{slate.date} · Eastern time · {slate.games.length} completed games</p>}
    {slate?.warning && <p>{slate.warning}</p>}
    {game && slate && <>
      <div className="daily-row">
        <button disabled={starting || !index} onClick={() => select(index - 1)}>Previous</button>
        <select disabled={starting} aria-label="Game" value={index} onChange={e => select(Number(e.target.value))}>
          {slate.games.map((g, i) => <option key={g.id} value={i}>{i + 1}. {g.title} · {videos.some(v => v.parsed?.bbref_id === g.key) ? 'Local' : g.urls.length ? 'Link found' : 'Needs link'}</option>)}
        </select>
        <button disabled={starting || index === slate.games.length - 1} onClick={() => select(index + 1)}>Next game</button>
      </div>
      <div className="daily-row">
        {game.urls.map((url, i) => <a key={url} href={url} target="_blank" rel="noreferrer">NBA highlights {i + 1} ↗</a>)}
        <a href={game.search} target="_blank" rel="noreferrer">Search YouTube ↗</a>
      </div>
      {uploadError && local.some(v => v.path === uploadError.path) && <p role="alert">{uploadError.message}</p>}
      {local.length ? local.map(v => {
        const job = latestUpload(jobs, v.name);
        return <div key={v.path}>
          <strong>{v.name}</strong> · {v.size_mb} MB
          {job && <p role="status">Last upload {job.status} {job.error}</p>}
          <div className="daily-row">
            <button disabled={starting || uploading} onClick={() => uploadAndOpen(v.path)}>
              {starting ? 'Starting upload…' : uploading ? 'Uploading…' :
                job?.status === 'completed' ? 'Upload again & open Splice' : 'Upload & open Splice'}
            </button>
            <button className="quiet" disabled={starting} onClick={() => open(v.path)}>Open Splice without uploading</button>
          </div>
        </div>;
      }) :
        <DownloadVideo key={game.id + game.urls.join()} initialUrl={game.urls[0]} onStarted={refresh} />}
      <p>Uploads run in the background while you work on the local film. Fetch missing game data, then mark the scoreboard and set timing in Splice. Start matching before switching films to keep your settings in the job.</p>
    </>}
  </section>;
}
