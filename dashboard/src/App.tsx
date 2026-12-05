import { AskSentinel } from "./components/AskSentinel";
import { ChaosPanel } from "./components/ChaosPanel";
import { Header } from "./components/Header";
import { IncidentDetail } from "./components/IncidentDetail";
import { IncidentList, sortIncidents } from "./components/IncidentList";
import { KnowledgeBase } from "./components/KnowledgeBase";
import { useHashRoute } from "./lib/hooks";
import { OverviewPage } from "./pages/Overview";
import { AppProvider, useApp } from "./state";
import { FleetProvider } from "./components/Fleet";
import { TeammatesPage } from "./pages/Teammates";
import { TeammatePage } from "./pages/TeammatePage";
import { NewArcMatePage } from "./pages/NewArcMate";

function IncidentsPage({ id }: { id?: string }) {
  const { incidents } = useApp();
  const sel = id ?? sortIncidents(incidents)[0]?.id;
  return (
    <div className="grid cols-split">
      <section className="panel" aria-labelledby="incs-h">
        <div className="panel-head"><div><h2 id="incs-h">Incidents</h2><p>Active first, by priority.</p></div></div>
        <IncidentList incidents={incidents} selected={sel} />
      </section>
      {sel ? <IncidentDetail id={sel} /> : <div className="panel empty">Select an incident.</div>}
    </div>
  );
}

function ChaosPage() {
  const { overview } = useApp();
  const services = overview?.services.map((s) => s.name) ?? [];
  return (
    <div className="grid">
      <ChaosPanel services={services} />
      <section className="panel">
        <div className="panel-head"><div><h2>Demo script</h2><p>A two-minute self-healing walkthrough.</p></div></div>
        <ol className="explain" style={{ margin: 0, paddingLeft: 20, display: "grid", gap: 6 }}>
          <li>Set mode to <b>Autonomous</b> and inject <b>crash</b> into <b>inventory</b>: a low-risk restart runs automatically and the Verifier confirms recovery.</li>
          <li>Inject <b>bad deploy</b> into <b>payments</b>: the Investigator links the error spike to the version bump and proposes a medium-risk <b>rollback</b> that waits for your approval.</li>
          <li>Inject <b>db pool exhaustion</b> into <b>dbproxy</b>: anything touching the database is high-risk and always needs a human.</li>
          <li>Engage the <b>kill switch</b> at any time to halt all automation; download the recovery report from the incident page.</li>
        </ol>
      </section>
    </div>
  );
}

function Routes() {
  const [page, arg] = useHashRoute();
  return (
    <>
      <a href="#main" className="sr-only">Skip to content</a>
      <Header page={page} />
      <main id="main">
        {page === "teammates" ? (arg === "new" ? <NewArcMatePage /> : arg ? <TeammatePage key={arg} id={arg} /> : <TeammatesPage />)
          : page === "incidents" ? <IncidentsPage id={arg} />
          : page === "kb" ? <KnowledgeBase />
          : page === "ask" ? <AskSentinel />
          : page === "chaos" ? <ChaosPage />
          : <OverviewPage />}
      </main>
    </>
  );
}

export default function App() {
  return <AppProvider><FleetProvider><Routes /></FleetProvider></AppProvider>;
}
