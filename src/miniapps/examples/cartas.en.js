const CONFLICTOS = ['Lies to protect someone', 'Finds something not meant to be seen', 'Is owed a favour and does not want it back', 'Someone given up for dead returns', 'Has to choose between two promises', 'Someone knows the secret', 'Loses the only tie to that place', 'Gets a letter written years ago', 'Has to ask for forgiveness', 'Takes a job without understanding it'];
function Cartas() {
  const personajes = useThings({ type: 'character' });
  const lugares = useThings({ type: 'place' });
  const propios = useList('conflictos');
  const guardadas = useList('guardadas', { order: 'newest' });
  const [mesa, setMesa] = useValue('mesa', null);
  const [pensando, setPensando] = useState(false);
  const conflictos = [...CONFLICTOS, ...propios.map(c => c.texto)];
  const otra = (lista, antes) => pick(lista.length > 1 ? lista.filter(x => (x.uri || x) !== (antes?.uri || antes)) : lista);
  const de = x => x ? { title: x.title, uri: x.uri } : null;
  const sacar = que => setMesa(m => ({ ...(que ? m : {}), ...(!que || que === 'quien' ? { quien: de(otra(personajes, m?.quien)) } : {}), ...(!que || que === 'donde' ? { donde: de(otra(lugares, m?.donde)) } : {}), ...(!que || que === 'pasa' ? { pasa: otra(conflictos, m?.pasa) } : {}), idea: '' }));
  const arranque = async () => { setPensando(true); try { const idea = await askModel(`Write the opening of a scene of a novel in three sentences. Character: ${mesa.quien?.title || 'anyone you like'}. Place: ${mesa.donde?.title || 'anywhere you like'}. Conflict: ${mesa.pasa}. No title.`); setMesa(m => ({ ...m, idea })); } catch (e) { toast(e.message); } finally { setPensando(false); } };
  const Carta = ({ que, label, hay, children }) => html`<Paper title=${label}><Stack tight><div>${children}</div><Row><Button small quiet icon="refresh-cw" disabled=${hay < 2} onClick=${() => sacar(que)}>Another</Button></Row></Stack></Paper>`;
  return html`
    <App title="Idea cards" summary=${mesa ? [mesa.quien?.title, mesa.donde?.title].filter(Boolean).join(', ') || mesa.pasa : 'No cards'}>
      ${(personajes.error || lugares.error) && html`<Notice>${personajes.error || lugares.error}</Notice>`}
      ${mesa ? html`<Grid min=${150}>
        <${Carta} que="quien" label="Who" hay=${personajes.length}>${mesa.quien ? html`<Button quiet onClick=${() => openThing(mesa.quien.uri)}>${mesa.quien.title}</Button>` : 'No saved characters'}</${Carta}>
        <${Carta} que="donde" label="Where" hay=${lugares.length}>${mesa.donde ? html`<Button quiet onClick=${() => openThing(mesa.donde.uri)}>${mesa.donde.title}</Button>` : 'No saved places'}</${Carta}>
        <${Carta} que="pasa" label="What happens" hay=${conflictos.length}>${mesa.pasa}</${Carta}>
      </Grid>` : html`<Empty title="Draw three cards" />`}
      <Row><Button main big icon="shuffle" onClick=${() => sacar()}>Draw cards</Button>${mesa && html`<Button icon="bookmark" onClick=${() => { guardadas.add({ quien: mesa.quien, donde: mesa.donde, pasa: mesa.pasa, idea: mesa.idea || '' }); toast('Kept'); }}>Keep</Button><Button quiet icon="wand-sparkles" disabled=${pensando} onClick=${arranque}>Write the opening</Button>`}</Row>
      ${mesa?.idea && html`<Paper>${mesa.idea}</Paper>`}
      <Section title="Kept" count=${guardadas.length}>
        <List of=${guardadas} limit=${20} empty="The ones you keep show here" item=${g => html`<Item title=${[g.quien?.title, g.donde?.title].filter(Boolean).join(', ') || g.pasa} detail=${g.idea || g.pasa} onClick=${() => setMesa({ quien: g.quien, donde: g.donde, pasa: g.pasa, idea: g.idea })} onRemove=${() => guardadas.remove(g)} />`} />
      </Section>
      <Section title="Your conflicts" count=${propios.length} fold="closed">
        <Add placeholder="One more" onAdd=${texto => propios.add({ texto })} />
        <List of=${propios} item=${c => html`<Item title=${c.texto} onRemove=${() => propios.remove(c)} />`} />
      </Section>
    </App>`;
}
run(Cartas);
