// Una ruleta con lo que hay en otra app: sale algo que no haya salido hace poco y se puede abrir allí.
function QueVemos() {
  const guardados = useThings({ type: 'video' });
  const propias = useList('propias');
  const salidas = useList('salidas', { order: 'newest' });
  const [descanso, setDescanso] = useValue('descanso', 7);
  const recientes = salidas.filter(s => daysBetween(s.at, now()) < descanso).map(s => s.title);
  const todas = [...guardados, ...propias];
  const opciones = todas.filter(o => !recientes.includes(o.title));
  const ultima = salidas[0];

  return html`
    <App title="Qué vemos" summary=${ultima ? `Salió «${ultima.title}» ${ago(ultima.at)}` : ''}>
      <Wheel options=${opciones} onPick=${o => salidas.add({ title: o.title, uri: o.uri || null })}
        empty=${todas.length ? 'Todo ha salido hace poco' : 'Añade algo para poder girar'} />
      ${ultima && ultima.uri && html`<Row><Button icon="external-link" onClick=${() => openThing(ultima.uri)}>Abrir «${ultima.title}»</Button></Row>`}
      ${guardados.error && html`<Notice bad>${guardados.error}</Notice>`}
      <Section title="Añadidas aquí" count=${propias.length}>
        <Add placeholder="Título" onAdd=${title => propias.add({ title })} />
        <List of=${propias} empty="Solo salen las de la otra app" item=${p => html`<Item title=${p.title} onRemove=${() => propias.remove(p)} />`} />
      </Section>
      <Section title="Han salido" count=${salidas.length} fold="closed">
        <Slider label="No repetir en" min=${0} max=${30} unit="días" value=${descanso} onChange=${setDescanso} />
        <List of=${salidas} empty="Nada todavía" item=${s => html`<Item title=${s.title} detail=${when(s.at)} onRemove=${() => salidas.remove(s)} />`} />
      </Section>
    </App>`;
}
run(QueVemos);
