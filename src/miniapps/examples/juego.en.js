const RATOS = [{ value: '30', label: 'Half an hour' }, { value: '120', label: 'An afternoon' }, { value: '999', label: 'No hurry' }];
function AQueJuego() {
  const juegos = useThings({ type: 'game', limit: 500 });
  const [rato, setRato] = useValue('rato', '120');
  const [largo, setLargo] = useValue('largo', null);
  const [ahora, setAhora] = useValue('ahora', null);
  const no = useList('no');
  const jugados = useList('jugados', { order: 'newest' });
  const vetados = no.map(n => n.uri);
  const horas = j => { const m = /(\d+(?:[.,]\d+)?)\s*h/.exec(j.summary || ''); return m ? parseFloat(m[1].replace(',', '.')) : null; };
  const vale = j => { const h = horas(j); if (vetados.includes(j.uri)) return false; if (h === null || !largo) return true; return largo === 'corto' ? h <= 12 : h > 12; };
  const posibles = juegos.filter(vale);
  const elegir = () => { const otro = pick(posibles.filter(j => j.uri !== ahora?.uri)) || posibles[0]; if (otro) setAhora({ uri: otro.uri, title: otro.title, summary: otro.summary }); };
  return html`
    <App title="What to play" summary=${ahora ? ahora.title : `${plural(posibles.length, 'game', 'games')} to choose from`}>
      <Row><Choice label="I have" options=${RATOS} value=${rato} onChange=${setRato} /><Choice label="I feel like" clear options=${[{ value: 'corto', label: 'Short' }, { value: 'largo', label: 'Long' }]} value=${largo} onChange=${setLargo} /></Row>
      ${juegos.loading ? html`<Loading>Reading your games</Loading>` : juegos.error ? html`<Notice bad action=${html`<Button small onClick=${juegos.reload}>Again</Button>`}>${juegos.error}</Notice>` : null}
      ${ahora ? html`<Thing uri=${ahora.uri} />` : html`<Empty title=${juegos.length ? 'Press and one comes up' : 'There are no saved games'} />`}
      <Row>
        <Button main big icon="shuffle" disabled=${!posibles.length} onClick=${elegir}>${ahora ? 'Another' : 'Choose'}</Button>
        ${ahora && html`<Button icon="play" onClick=${() => { jugados.add({ uri: ahora.uri, title: ahora.title, rato }); openThing(ahora.uri); }}>This one</Button>
        <Button quiet onClick=${() => { no.add({ uri: ahora.uri, title: ahora.title }); elegir(); }}>Don't suggest it again</Button>`}
      </Row>
      <Section title="The latest" count=${jugados.length}><List of=${jugados} limit=${10} empty="None yet" item=${j => html`<Item title=${j.title} detail=${when(j.at)} onClick=${() => openThing(j.uri)} onRemove=${() => jugados.remove(j)} />`} /></Section>
      ${no.length > 0 && html`<Section title="Left out" count=${no.length} fold="closed"><List of=${no} item=${n => html`<Item title=${n.title} onRemove=${() => no.remove(n)} />`} /></Section>`}
    </App>`;
}
run(AQueJuego);
