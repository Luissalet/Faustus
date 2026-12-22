function Coste() {
  const [p, setP] = useValue('pieza', { nombre: '', gramos: 80, horas: 5, unidades: 1 });
  const [a, setA] = useValue('ajustes', { kilo: 20, vatios: 120, luz: 0.15, maquina: 0.2, fallos: 5, mano: 0, margen: 60 });
  const hechas = useList('hechas', { order: 'newest' });
  const material = (p.gramos || 0) / 1000 * (a.kilo || 0);
  const luz = (p.horas || 0) * (a.vatios || 0) / 1000 * (a.luz || 0);
  const desgaste = (p.horas || 0) * (a.maquina || 0);
  const fallos = (material + luz) * (a.fallos || 0) / 100;
  const coste = material + luz + desgaste + fallos + (a.mano || 0);
  const precio = coste * (1 + (a.margen || 0) / 100);
  const uds = Math.max(1, p.unidades || 1);
  const campo = (o, set, k, label, unit, step) => html`<Field label=${label} type="number" unit=${unit} min=${0} step=${step || 1} value=${o[k]} onChange=${v => set(x => ({ ...x, [k]: v }))} />`;
  return html`
    <App title="Coste de impresión" summary=${`${money(coste * uds)} de coste`}>
      <Row between end>
        <Big value=${money(precio * uds)} label="precio" detail=${uds > 1 ? `${money(precio)} cada una` : ''} />
        <Big size="small" value=${money(coste * uds)} label="coste" />
      </Row>
      <Grid min=${140}>
        <Field label="Pieza" value=${p.nombre} placeholder="Soporte" onChange=${v => setP(x => ({ ...x, nombre: v }))} />
        ${campo(p, setP, 'gramos', 'Material', 'g')}
        ${campo(p, setP, 'horas', 'Tiempo', 'h', 0.25)}
        <Stepper label="Unidades" min=${1} max=${999} value=${uds} onChange=${v => setP(x => ({ ...x, unidades: v }))} />
      </Grid>
      <Chart kind="parts" format=${money} data=${[{ label: 'Material', value: material }, { label: 'Luz', value: luz }, { label: 'Máquina', value: desgaste }, { label: 'Fallos', value: fallos }, { label: 'Mano de obra', value: a.mano || 0 }].filter(x => x.value > 0)} />
      <Row><Button main icon="save" disabled=${!p.nombre} onClick=${() => hechas.add({ nombre: p.nombre, gramos: p.gramos, horas: p.horas, unidades: uds, coste: coste * uds, precio: precio * uds })}>Guardar la pieza</Button></Row>
      <Section title="Guardadas" count=${hechas.length}>
        <List of=${hechas} limit=${12} empty="Ponle nombre a la pieza para guardarla" item=${h => html`<Item title=${h.nombre} detail=${`${num(h.gramos)} g, ${dur(h.horas * 3600)}, ${plural(h.unidades, 'unidad', 'unidades')}`} after=${money(h.precio)} onClick=${() => setP({ nombre: h.nombre, gramos: h.gramos, horas: h.horas, unidades: h.unidades })} onRemove=${() => hechas.remove(h)} />`} />
      </Section>
      <Section title="Precios" fold="closed">
        <Grid min=${140}>
          ${campo(a, setA, 'kilo', 'Bobina de 1 kg', '€', 0.5)}${campo(a, setA, 'vatios', 'Consumo', 'W', 10)}${campo(a, setA, 'luz', 'Luz', '€/kWh', 0.01)}
          ${campo(a, setA, 'maquina', 'Desgaste', '€/h', 0.05)}${campo(a, setA, 'fallos', 'Fallos', '%')}${campo(a, setA, 'mano', 'Mano de obra', '€', 0.5)}${campo(a, setA, 'margen', 'Margen', '%', 5)}
        </Grid>
      </Section>
    </App>`;
}
run(Coste);
