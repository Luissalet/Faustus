function Bobinas() {
  const bobinas = useList('bobinas');
  const gastos = useList('gastos', { order: 'newest' });
  const quedan = b => Math.max(0, (b.gramos || 0) - sum(gastos.filter(g => g.bobina === b.id), 'gramos'));
  const filas = bobinas.map(b => ({ ...b, quedan: quedan(b) }));
  const pocas = filas.filter(f => f.quedan < 150 && !f.gastada);
  const vivas = filas.filter(f => !f.gastada);
  const campos = [{ name: 'nombre', label: 'Color', required: true, placeholder: 'Negro mate' }, { name: 'material', label: 'Material', type: 'choice', options: ['PLA', 'PETG', 'ABS', 'TPU', 'Resina'], default: 'PLA' }, { name: 'gramos', label: 'Gramos', type: 'number', required: true, default: 1000, min: 1 }, { name: 'color', label: 'Muestra', type: 'color' }];
  const gastar = async b => { const r = await askFor(`Gastar de ${b.nombre}`, [{ name: 'pieza', label: 'Pieza' }, { name: 'gramos', label: 'Gramos', type: 'number', required: true, min: 1, check: v => v > quedan(b) ? `Quedan ${num(quedan(b))} g` : '' }]); if (r) gastos.add({ ...r, bobina: b.id }); };
  const nueva = async () => { const r = await askFor('Nueva bobina', campos); if (r) bobinas.add(r); };
  return html`
    <App title="Bobinas" summary=${pocas.length ? `${pocas.map(p => p.nombre).join(', ')}: queda poco` : `${num(sum(vivas, 'quedan') / 1000, 1)} kg en ${plural(vivas.length, 'bobina', 'bobinas')}`} actions=${html`<Button small icon="plus" onClick=${nueva}>Bobina</Button>`}>
      ${bobinas.length ? html`<Stack>
        ${sortBy(vivas, 'quedan').map(b => html`<div key=${b.id}><Meter label=${`${b.nombre}, ${b.material}`} value=${b.quedan} max=${b.gramos} detail=${`${num(b.quedan)} g`} active=${b.quedan < 150} />
          <Row><Button small icon="minus" onClick=${() => gastar(b)}>Gastar</Button><Button small quiet onClick=${async () => { const r = await askFor(b.nombre, campos, { value: b }); if (r) bobinas.update(b.id, r); }}>Editar</Button><Button small quiet onClick=${() => bobinas.update(b.id, { gastada: true })}>Acabada</Button></Row></div>`)}
      </Stack>` : html`<Empty title="Sin bobinas" action=${html`<Button main icon="plus" onClick=${nueva}>Añadir la primera</Button>`} />`}
      <Section title="Gastado" count=${gastos.length}>
        <List of=${gastos} limit=${15} empty="Lo que gastes sale aquí" item=${g => html`<Item title=${g.pieza || 'Sin nombre'} detail=${`${bobinas.get(g.bobina)?.nombre || 'Bobina quitada'}, ${when(g.at)}`} after=${`${num(g.gramos)} g`} onRemove=${() => gastos.remove(g)} />`} />
      </Section>
    </App>`;
}
run(Bobinas);
