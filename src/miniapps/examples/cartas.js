const CONFLICTOS = ['Miente para proteger a alguien', 'Encuentra algo que no debía ver', 'Le deben un favor que no quiere cobrar', 'Vuelve quien daban por muerto', 'Tiene que elegir entre dos promesas', 'Alguien sabe su secreto', 'Pierde lo único que le ataba allí', 'Recibe una carta de hace años', 'Tiene que pedir perdón', 'Acepta un encargo que no entiende'];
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
  const arranque = async () => { setPensando(true); try { const idea = await askModel(`Escribe en tres frases el arranque de una escena de novela. Personaje: ${mesa.quien?.title || 'quien quieras'}. Lugar: ${mesa.donde?.title || 'donde quieras'}. Conflicto: ${mesa.pasa}. Sin título.`); setMesa(m => ({ ...m, idea })); } catch (e) { toast(e.message); } finally { setPensando(false); } };
  const Carta = ({ que, label, hay, children }) => html`<Paper title=${label}><Stack tight><div>${children}</div><Row><Button small quiet icon="refresh-cw" disabled=${hay < 2} onClick=${() => sacar(que)}>Otra</Button></Row></Stack></Paper>`;
  return html`
    <App title="Cartas de ideas" summary=${mesa ? [mesa.quien?.title, mesa.donde?.title].filter(Boolean).join(', ') || mesa.pasa : 'Sin carta'}>
      ${(personajes.error || lugares.error) && html`<Notice>${personajes.error || lugares.error}</Notice>`}
      ${mesa ? html`<Grid min=${150}>
        <${Carta} que="quien" label="Quién" hay=${personajes.length}>${mesa.quien ? html`<Button quiet onClick=${() => openThing(mesa.quien.uri)}>${mesa.quien.title}</Button>` : 'Sin personajes guardados'}</${Carta}>
        <${Carta} que="donde" label="Dónde" hay=${lugares.length}>${mesa.donde ? html`<Button quiet onClick=${() => openThing(mesa.donde.uri)}>${mesa.donde.title}</Button>` : 'Sin lugares guardados'}</${Carta}>
        <${Carta} que="pasa" label="Qué pasa" hay=${conflictos.length}>${mesa.pasa}</${Carta}>
      </Grid>` : html`<Empty title="Saca tres cartas" />`}
      <Row><Button main big icon="shuffle" onClick=${() => sacar()}>Sacar cartas</Button>${mesa && html`<Button icon="bookmark" onClick=${() => { guardadas.add({ quien: mesa.quien, donde: mesa.donde, pasa: mesa.pasa, idea: mesa.idea || '' }); toast('Guardada'); }}>Guardar</Button><Button quiet icon="wand-sparkles" disabled=${pensando} onClick=${arranque}>Escribir el arranque</Button>`}</Row>
      ${mesa?.idea && html`<Paper>${mesa.idea}</Paper>`}
      <Section title="Guardadas" count=${guardadas.length}>
        <List of=${guardadas} limit=${20} empty="Las que guardes salen aquí" item=${g => html`<Item title=${[g.quien?.title, g.donde?.title].filter(Boolean).join(', ') || g.pasa} detail=${g.idea || g.pasa} onClick=${() => setMesa({ quien: g.quien, donde: g.donde, pasa: g.pasa, idea: g.idea })} onRemove=${() => guardadas.remove(g)} />`} />
      </Section>
      <Section title="Tus conflictos" count=${propios.length} fold="closed">
        <Add placeholder="Uno más" onAdd=${texto => propios.add({ texto })} />
        <List of=${propios} item=${c => html`<Item title=${c.texto} onRemove=${() => propios.remove(c)} />`} />
      </Section>
    </App>`;
}
run(Cartas);
