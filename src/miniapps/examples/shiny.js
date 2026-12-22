const METODOS = [{ value: '4096', label: 'Salvaje, 1/4096' }, { value: '1365', label: 'Con amuleto, 1/1365' }, { value: '683', label: 'Masuda, 1/683' }, { value: '512', label: 'Masuda y amuleto, 1/512' }];
function Caza() {
  const cazas = useList('cazas', { order: 'newest' });
  const [cual, setCual] = useValue('actual', null);
  const caza = cazas.find(c => c.id === cual && !c.fin) || cazas.find(c => !c.fin);
  const acabadas = cazas.filter(c => c.fin);
  const uno = caza ? 1 / Number(caza.metodo) : 0;
  const prob = caza ? 1 - Math.pow(1 - uno, caza.n) : 0;
  const sumar = k => { if (caza) cazas.update(caza.id, o => ({ n: Math.max(0, o.n + k) })); };
  const nueva = async () => { const r = await askFor('Nueva caza', [{ name: 'nombre', label: 'Pokémon', required: true }, { name: 'metodo', label: 'Método', type: 'choice', options: METODOS, required: true, default: '4096' }]); if (r) { const c = cazas.add({ ...r, n: 0 }); setCual(c.id); } };
  useKey(' ', () => sumar(1));
  return html`
    <App title="Caza shiny" summary=${caza ? `${caza.nombre}, ${num(caza.n)} encuentros` : plural(acabadas.length, 'conseguido', 'conseguidos')} actions=${html`<Button small icon="plus" onClick=${nueva}>Caza</Button>`}>
      ${caza ? html`<${Fragment}>
        ${cazas.filter(c => !c.fin).length > 1 && html`<Choice label="Caza" options=${cazas.filter(c => !c.fin).map(c => ({ value: c.id, label: c.nombre }))} value=${caza.id} onChange=${setCual} />`}
        <Big value=${num(caza.n)} label=${caza.nombre} detail=${`${pct(prob)} de que ya hubiera salido`} />
        <Row><Button main big icon="plus" onClick=${() => sumar(1)}>Encuentro</Button><Button big icon="minus" title="Quitar uno" onClick=${() => sumar(-1)} /></Row>
        <Meter label="Hasta la media" value=${caza.n} max=${Number(caza.metodo)} detail=${`1 de cada ${num(Number(caza.metodo))}`} />
        <Row><Button icon="sparkles" sure="¿Ha salido?" onClick=${() => cazas.update(caza, { fin: now() })}>Ha salido</Button></Row>
      </${Fragment}>` : html`<Empty title="Sin caza en marcha" action=${html`<Button main icon="plus" onClick=${nueva}>Empezar una</Button>`} />`}
      <Section title="Conseguidos" count=${acabadas.length}>
        <List of=${sortBy(acabadas, 'fin', true)} limit=${20} empty="Todavía ninguno" item=${c => html`<Item title=${c.nombre} detail=${`${day(c.fin)}, ${METODOS.find(m => m.value === c.metodo)?.label || ''}`} after=${num(c.n)} onRemove=${() => cazas.remove(c)} />`} />
      </Section>
    </App>`;
}
run(Caza);
