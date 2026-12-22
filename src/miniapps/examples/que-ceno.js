function QueCeno() {
  const recetas = useThings({ app: 'cookhoard', type: 'recipe' });
  const cenas = useList('cenas', { order: 'newest' });
  const [descanso, setDescanso] = useValue('descanso', 5);
  const recientes = cenas.filter(c => daysBetween(c.at, now()) < descanso).map(c => c.uri);
  const opciones = recetas.filter(r => !recientes.includes(r.uri));
  const ultima = cenas[0];

  return html`
    <App title="Qué ceno" summary=${ultima ? `${ultima.title}, ${ago(ultima.at)}` : 'Sin decidir'}>
      ${recetas.loading ? html`<Loading>Leyendo las recetas</Loading>` : recetas.error ? html`<Notice bad>${recetas.error}</Notice>` : html`
        <Wheel options=${opciones} label="Girar" empty=${recetas.length ? 'Todas han salido hace poco' : 'No hay recetas guardadas'} onPick=${r => cenas.add({ title: r.title, uri: r.uri })} />`}
      ${ultima && html`<Row><Button icon="external-link" onClick=${() => openThing(ultima.uri)}>Abrir la receta</Button></Row>`}
      <Section title="Cenas" count=${cenas.length}>
        <Slider label="No repetir en" min=${0} max=${20} unit="días" value=${descanso} onChange=${setDescanso} />
        <List of=${cenas} limit=${10} empty="Gira la ruleta para empezar" item=${c => html`<Item title=${c.title} detail=${when(c.at)} onRemove=${() => cenas.remove(c)} />`} />
      </Section>
    </App>`;
}
run(QueCeno);
