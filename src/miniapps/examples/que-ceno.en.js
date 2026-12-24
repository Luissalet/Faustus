function QueCeno() {
  const recetas = useThings({ app: 'cookhoard', type: 'recipe' });
  const cenas = useList('cenas', { order: 'newest' });
  const [descanso, setDescanso] = useValue('descanso', 5);
  const recientes = cenas.filter(c => daysBetween(c.at, now()) < descanso).map(c => c.uri);
  const opciones = recetas.filter(r => !recientes.includes(r.uri));
  const ultima = cenas[0];

  return html`
    <App title="What's for dinner" summary=${ultima ? `${ultima.title}, ${ago(ultima.at)}` : 'Not decided'}>
      ${recetas.loading ? html`<Loading>Reading the recipes</Loading>` : recetas.error ? html`<Notice bad>${recetas.error}</Notice>` : html`
        <Wheel options=${opciones} label="Spin" empty=${recetas.length ? 'All of them came up lately' : 'There are no saved recipes'} onPick=${r => cenas.add({ title: r.title, uri: r.uri })} />`}
      ${ultima && html`<Row><Button icon="external-link" onClick=${() => openThing(ultima.uri)}>Open the recipe</Button></Row>`}
      <Section title="Dinners" count=${cenas.length}>
        <Slider label="No repeats for" min=${0} max=${20} unit="days" value=${descanso} onChange=${setDescanso} />
        <List of=${cenas} limit=${10} empty="Spin the wheel to start" item=${c => html`<Item title=${c.title} detail=${when(c.at)} onRemove=${() => cenas.remove(c)} />`} />
      </Section>
    </App>`;
}
run(QueCeno);
