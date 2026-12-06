# Roteiro de reprodução das topologias MLP no Vivado e no PYNQ-Z1

Use este roteiro para repetir a criação, a simulação e a implementação de
cada preset da branch `topologies`. Para comparar recursos entre redes, gere
um projeto novo por topologia e guarde os relatórios junto ao identificador
do build. A simulação comportamental valida o modelo RTL com os arquivos de
entrada. A implementação e o teste na placa verificam outras etapas do fluxo.

## 1. Criar um projeto por topologia

Use **Vivado 2022.2** com suporte a Zynq-7000. A partir da raiz do repositório,
registre o resultado de `git rev-parse HEAD` e `git status --short`. Isso
identifica a revisão e eventuais alterações locais que entram no build. Deixe
os diretórios de saída fora do repositório, ausentes ou vazios.

Execute o comando da topologia desejada em um terminal com o Vivado no
`PATH`. Execute os cinco comandos se for comparar todas as redes.

```bash
vivado -mode batch -source Vivado/topologies/64_32/create_project.tcl
vivado -mode batch -source Vivado/topologies/256/create_project.tcl
vivado -mode batch -source Vivado/topologies/256_128/create_project.tcl
vivado -mode batch -source Vivado/topologies/500_500/create_project.tcl
vivado -mode batch -source Vivado/topologies/512_256_128/create_project.tcl
```

| Preset | Rede | Projeto criado em relação à raiz do repositório | Arquivos de pesos e biases |
| --- | --- | --- | --- |
| `64_32` | 784 → 64 → 32 → 10 | `../mlp_64_32_vivado/mlp_64_32.xpr` | `H1` a `H3` em `Vivado/updated_mlp_wrapper.srcs/sources_1/new/` |
| `256` | 784 → 256 → 10 | `../mlp_256_vivado/mlp_256.xpr` | `H1` e `H2` em `Vivado/topologies/256/mem/` |
| `256_128` | 784 → 256 → 128 → 10 | `../mlp_256_128_vivado/mlp_256_128.xpr` | `H1` a `H3` em `Vivado/topologies/256_128/mem/` |
| `500_500` | 784 → 500 → 500 → 10 | `../mlp_500_500_vivado/mlp_500_500.xpr` | `H1` a `H3` em `Vivado/topologies/500_500/mem/` |
| `512_256_128` | 784 → 512 → 256 → 128 → 10 | `../mlp_512_256_128_vivado/mlp_512_256_128.xpr` | `H1` a `H4` em `Vivado/topologies/512_256_128/mem/` |

Para guardar um novo build mesmo quando o diretório padrão já existe, use
`-tclargs` com outro caminho. O segundo argumento, opcional, aponta para um
conjunto de memórias treinadas da mesma topologia.

```bash
vivado -mode batch -source Vivado/topologies/256_128/create_project.tcl \
  -tclargs ../mlp_256_128_revisao_2
```

O script exige o prefixo `mlp_<preset>_` também para memórias fornecidas
em um diretório personalizado. Por exemplo, a primeira camada de
`512_256_128` usa `mlp_512_256_128_H1W.mem` e `mlp_512_256_128_H1B.mem`.
O script valida o formato hexadecimal e a quantidade de palavras, copia
os arquivos para o diretório do projeto e registra as cópias como fontes.
Para conferir o conteúdo, compare o SHA-256 de cada cópia ao arquivo de
origem e registre os hashes do build.
[Manifesto de pesos e biases](../Vivado/topologies/memory_manifest.json) ·
[Manifesto dos lotes de teste](../Vivado/topologies/test_data/mnist_batches/manifest.json)

Uma alteração futura no arquivo de origem exige criar outro projeto ou
atualizar explicitamente a cópia registrada e refazer a síntese e a
implementação.

Para memórias exportadas pelos notebooks atuais, mantenha
`weight_format.txt` no diretório passado como segundo argumento de
`-tclargs`. O marcador `Q4.28` configura pesos e vieses com 28 bits
fracionários para síntese e simulação. As entradas e saídas da MLP
continuam com 22 bits fracionários. Diretórios sem marcador usam o
formato Q10.22 legado.

Por exemplo, os dois hashes abaixo devem coincidir para o primeiro arquivo
de pesos do projeto padrão `256_128`. Repita para cada memória.

```bash
sha256sum Vivado/topologies/256_128/mem/mlp_256_128_H1W.mem \
  ../mlp_256_128_vivado/mlp_256_128_H1W.mem
```

### Conferir o projeto antes de rodar

Abra apenas o `.xpr` da topologia escolhida. Na Tcl Console do Vivado, execute
os comandos abaixo e confira a lista de compilação e o block design.

```tcl
get_property PART [current_project]
get_property TOP [get_filesets sources_1]
get_property TOP [get_filesets sim_1]
get_files -compile_order sources -used_in synthesis
get_files -of_objects [get_filesets sources_1] *.mem
get_files -of_objects [get_filesets sim_1] *.mem
open_bd_design [get_files */mlp_design.bd]
get_bd_cells mlp_0
get_property CONFIG.PCW_FPGA0_PERIPHERAL_FREQMHZ [get_bd_cells processing_system7_0]
validate_bd_design
```

- A peça deve ser `xc7z020clg400-1`, o top de síntese
  `mlp_design_wrapper` e o top de simulação `mlp_variant_tb`.
- Deve haver um único adaptador `mlp.v` correspondente ao preset, junto
  do RTL compartilhado. Confira nele `HIDDEN_LAYERS`, as dimensões das camadas
  ativas e `N_MULT=2`. A configuração representa duas multiplicações em
  paralelo por camada e mantém a interface AXI Stream de 32 bits.
- Em `sources_1`, confira os caminhos das memórias copiadas no projeto. Em
  `sim_1`, confira os dez pares `test_samples_NN.mem` e
  `test_labels_NN.mem`, de `00` a `09`. As dimensões de cada memória
  estão na [tabela de pesos e biases](../Vivado/topologies/README.md#trained-memory-files).
- A célula `mlp_0` deve aparecer no `mlp_design` ligado ao `axi_dma_0`.
  O gerador carrega a base `PYNQ/mlp.tcl` e configura o FCLK0 para
  **50 MHz** antes de gerar os produtos do block design.
- Para um projeto Q4.28, confira que
  `get_property CONFIG.WEIGHT_FRACTION_BITS [get_bd_cells mlp_0]` retorna
  `28` e que `get_property VERILOG_DEFINE [get_filesets sim_1]` inclui
  `MLP_WEIGHT_FRACTION_BITS=28`.

## 2. Validar com simulação comportamental no XSim

Comece com dez imagens do lote `00`. Na Tcl Console, depois de fechar
qualquer simulação aberta, execute o bloco abaixo. Na interface gráfica, a
mesma ação corresponde a **Run Simulation → Run Behavioral Simulation**,
após configurar os generics.

```tcl
set_property generic {BATCH_ID=0 NUM_TESTS=10} [get_filesets sim_1]
launch_simulation -mode behavioral
```

O projeto já inclui um perfil leve que executa `run all` automaticamente
ao iniciar a simulação.
Acompanhe a conclusão no console e no `mnist_batch_00_log.txt`, na pasta
da simulação XSim, normalmente
`<projeto>.sim/sim_1/behav/xsim/` dentro do projeto gerado. O resumo tem a
forma `Batch 0 completed 10 images, ... correct, accuracy ...%`. Confira
que há uma linha por imagem, com classes previstas e esperadas e índices de
0 a 9 neste exemplo.

| Preset | Acertos de referência nas dez primeiras imagens do lote `00` |
| --- | ---: |
| `64_32` | 10/10 |
| `256` | 9/10 |
| `256_128` | 10/10 |
| `500_500` | 10/10 |
| `512_256_128` | 10/10 |

As referências acima vêm de simulações Verilator com o RTL de duas
multiplicações e os pesos versionados. Para o `64_32`, a referência do lote
`00` completo é **967/1.000**, ou **96,70%**. O testbench verifica formato
dos dados, conclusão dos frames, valores indefinidos e `TLAST` no décimo
score. A acurácia é calculada a partir do maior score com sinal e aparece
como uma métrica no resumo.

Para rodar o lote completo, feche a simulação e abra outra com os generics
alterados. Faça o mesmo para cada `BATCH_ID` de 0 a 9. O exemplo usa o lote
`03`, que cobre os índices de 3.000 a 3.999. Guarde o log antes de repetir
o mesmo lote, pois o testbench reutiliza o nome do arquivo.

```tcl
close_sim
set_property generic {BATCH_ID=3 NUM_TESTS=1000} [get_filesets sim_1]
launch_simulation -mode behavioral
```

O clock do testbench tem período de **20 ns**. Ele instancia diretamente
`mlp`, entrega 784 palavras por imagem e lê dez scores. Assim, um resultado
correto demonstra que o RTL simulado leu as memórias e classificou as
entradas desse lote. A inferência física das ROMs, o fechamento de timing e
o caminho PS–DMA–MLP da placa são verificados nas etapas seguintes.

## 3. Sintetizar, implementar e verificar os relatórios

Feche a simulação antes de iniciar as runs. Na GUI, execute **Run Synthesis**,
abra o resultado e salve os relatórios. Depois execute **Run Implementation**
até o roteamento e abra **Open Implemented Design**. O equivalente abaixo
pode ser executado no Vivado em modo Tcl com o `.xpr` aberto. Execute cada
bloco separadamente e confira o status da run antes de prosseguir.

```tcl
set project_dir [get_property DIRECTORY [current_project]]
set reports [file join $project_dir reports]
file mkdir $reports

launch_runs synth_1 -jobs 4
wait_on_run synth_1
get_property STATUS [get_runs synth_1]
```

Com a síntese concluída com sucesso, abra o resultado e gere os relatórios.
O relatório hierárquico ajuda a separar o custo de `mlp_0` do restante do
block design.

Nos projetos atuais, o block design usa síntese global. Antes de
`synth_design`, o hook de `synth_1` valida as cópias registradas e as copia
para a pasta da run. No `runme.log`, confira as linhas `MLP synthesis memory`
com caminhos e contagem de palavras, seguidas das mensagens de leitura e
inferência de memória. Gere um projeto novo para usar esse fluxo.

```tcl
open_run synth_1
report_utilization -file [file join $reports synth_utilization.rpt]
report_utilization -hierarchical -file [file join $reports synth_hierarchy.rpt]
close_design

launch_runs impl_1 -to_step route_design -jobs 4
wait_on_run impl_1
get_property STATUS [get_runs impl_1]
```

Durante a implementação, o Vivado verifica se o netlist cabe no
`xc7z020clg400-1`. Se a utilização real exceder a capacidade, procure erros
de recursos, como `[DRC UTLZ-1]`, no `runme.log` de `impl_1`. Mantenha
as verificações nativas ativas e só siga para o bitstream quando o
roteamento terminar com sucesso. A decisão de capacidade deve usar o
mapeamento físico que a síntese produziu.

Com o roteamento concluído com sucesso, gere o conjunto pós-implementação.

```tcl
open_run impl_1
report_clocks -file [file join $reports routed_clocks.rpt]
report_route_status -file [file join $reports routed_status.rpt]
report_timing_summary -file [file join $reports routed_timing.rpt]
report_drc -file [file join $reports routed_drc.rpt]
report_utilization -file [file join $reports routed_utilization.rpt]
report_utilization -hierarchical -file [file join $reports routed_hierarchy.rpt]
```

Confirme que o roteamento terminou e que as restrições de setup, hold e
largura de pulso foram atendidas. No resumo de timing, confira se WNS e WHS
são não negativos e se TNS e THS são zero. Confira o período do clock que
chega à MLP e se os caminhos que precisam de restrição estão cobertos. Resolva os erros
de DRC e analise os avisos relevantes antes de exportar o bitstream. Use os
relatórios do mesmo estágio para comparar topologias, com o mesmo dispositivo,
clock, versão do Vivado e estratégia de implementação. Registre também
`N_MULT`, hashes das memórias, lote, número de imagens, acertos e nome da run.

### Investigar a BRAM quase constante

Nos três relatórios roteados analisados, a hierarquia tinha o número
esperado de camadas, mas a ROM da primeira camada ocupava 104 RAMB36 em
todos os casos.

| Preset | Pesos esperados na primeira camada | RAMB36 em `hidden1/weight_rom` | RAMB18 |
| --- | ---: | ---: | ---: |
| `64_32` | 50.176 | 104 | 0 |
| `256` | 200.704 | 104 | 0 |
| `512_256_128` | 401.408 | 104 | 0 |

O arquivo treinado da primeira camada de `512_256_128` contém 351.232
palavras adicionais em relação à `64_32`, todas diferentes de zero.
Na `512_256_128`, a segunda camada também aparece com apenas um RAMB36 e
um RAMB18 para 131.072 pesos esperados, e a terceira com dois RAMB18 para
32.768 pesos. O padrão é compatível com memórias carregadas de forma
incompleta ou com o reaproveitamento dos nomes genéricos antigos. O
relatório hierárquico registra recursos e instâncias. A identificação
do arquivo realmente lido depende do log de síntese ou da inspeção da
inicialização no netlist.

A tabela mostra o espaço bruto necessário para armazenar os pesos em palavras
de 32 bits. O cálculo divide `palavras × 32` por 36.864 bits, a capacidade
bruta de um bloco BRAM36, e arredonda para cima.

| Preset | Palavras de peso | Bits brutos | BRAM36 para armazenamento bruto |
| --- | ---: | ---: | ---: |
| `64_32` | 52.544 | 1.681.408 | 46 |
| `256` | 203.264 | 6.504.448 | 177 |
| `256_128` | 234.752 | 7.512.064 | 204 |
| `500_500` | 647.000 | 20.704.000 | 562 |
| `512_256_128` | 566.528 | 18.128.896 | 492 |

O PYNQ-Z1 tem **140 BRAM36 equivalentes**. A tabela considera armazenamento
integral de pesos na BRAM e deixa de fora biases, buffers, geometria e portas.
O Vivado pode simplificar bits constantes, mapear partes da ROM para lógica
ou usar outra organização de blocos. Com `N_MULT=2`, a ROM entrega duas
palavras adjacentes por leitura e a entrada da primeira camada fica em um
array de registradores. Esses detalhes afetam a implementação.

Se o total continuar quase igual entre redes de tamanhos diferentes, faça
as checagens na ordem abaixo.

1. **Identidade da run.** Confirme o caminho do `.xpr`, o adaptador em
   `sources_1` e os hashes das cópias das memórias. Abra o resultado de
   implementação desse projeto antes de gerar o relatório. Confira também a
   run de síntese fora de contexto da célula `mlp_0`, quando presente.
2. **Recursos da MLP.** Nos relatórios hierárquicos, localize `mlp_0` e
   compare BRAM, LUTs, registradores e DSPs. Use a mesma unidade ao combinar
   `RAMB36E1` e `RAMB18E1`. Dois blocos de 18 Kb equivalem a um tile de
   36 Kb. Se a síntese principal exibir `mlp_0` como um bloco sem lógica
   visível, consulte a síntese fora de contexto e o design implementado.
3. **Inicialização e inferência.** Leia os logs de `synth_1` e da síntese
   fora de contexto. O caminho de `runme.log` fica no diretório da run,
   disponível via `get_property DIRECTORY [get_runs synth_1]` para a
   síntese principal. Procure referências a `H*W.mem`, avisos de
   `$readmemh`, falhas de abertura, inicialização incompleta e remoção por
   constantes. Confira como as instâncias de ROM de cada camada foram
   mapeadas, incluindo o uso de BRAM e de lógica. Quando houver primitivas
   BRAM, confira suas propriedades de inicialização no design sintetizado.
4. **Equivalência funcional.** Se a origem do mapeamento continuar incerta,
   compare os dez scores brutos de algumas imagens conhecidas no RTL, no
   modelo pós-síntese e na placa. Para simular o top sintetizado
   `mlp_design_wrapper`, use um testbench com a interface do sistema. O
   testbench fornecido instancia diretamente `mlp`. Uma alternativa para
   isolar o problema é sintetizar e comparar apenas a MLP, com as mesmas
   memórias e parâmetros.

Com o design sintetizado ou roteado aberto, liste as primitivas BRAM e os
caminhos hierárquicos para identificar a qual bloco cada uma pertence.

```tcl
foreach cell [get_cells -quiet -hierarchical -filter {REF_NAME =~ RAMB*}] {
    puts "[get_property REF_NAME $cell] $cell"
}
```

A primeira camada de `256` e `256_128` tem exatamente 200.704 pesos em ambos
os casos. Como cada camada usa dois multiplicadores, redes com a mesma
quantidade de camadas também podem ter contagens de DSP próximas. Para
investigar a diferença em memória, compare as ROMs de cada estágio além do
total do dispositivo.

Uma BRAM constante, sozinha, deixa em aberto como os pesos foram
implementados. Se a síntese indicar que a rede precisa de mais memória do
que a placa comporta, faça a comparação com uma representação que caiba no
dispositivo e valide novamente os scores dessa representação.

## 4. Gerar o bitstream e testar no PYNQ-Z1

Com o design roteado aprovado e aberto, gere o bitstream na GUI com
**Generate Bitstream** ou execute `write_bitstream` no Vivado Tcl.
Para exportar com os nomes esperados pelo notebook, o exemplo abaixo usa
`64_32`. Substitua `preset` pelo identificador real do projeto ativo.

```tcl
set preset 64_32
set stem mlp_$preset
set project_dir [get_property DIRECTORY [current_project]]
set export_dir [file join $project_dir export]
set hwh [file join $project_dir ${stem}.gen sources_1 bd mlp_design hw_handoff mlp_design.hwh]

if {![file isfile $hwh]} {
    error "Localize o mlp_design.hwh gerado por este block design antes de exportar"
}
file mkdir $export_dir
write_bitstream [file join $export_dir ${stem}.bit]
file copy $hwh [file join $export_dir ${stem}.hwh]
```

Se a configuração do Vivado usar outro caminho para o handoff, localize o
`mlp_design.hwh` do mesmo projeto. Ao usar a GUI para gerar o bitstream, o
arquivo costuma aparecer em
`mlp_<preset>.runs/impl_1/mlp_design_wrapper.bit`. Copie e renomeie os
dois arquivos do mesmo build com o mesmo stem. Guarde também o Tcl do
block design exportado a partir desse projeto para referência. Após a
exportação do par, execute o bloco abaixo na mesma sessão Tcl.

```tcl
close_design
open_bd_design [get_files */mlp_design.bd]
write_bd_tcl [file join $export_dir ${stem}.tcl]
```

Copie o par para o diretório da topologia na placa, por exemplo
`/home/xilinx/vivado_projects/topologies/64-32/`. O identificador do
projeto usa sublinhados, e o nome da pasta padrão na placa usa hífens.
Abra o notebook correspondente, ajuste `TOPOLOGIES_DIR`, `BITSTREAM` ou
`TEST_DIR` se necessário e use os mesmos dez lotes MNIST.
[Notebooks PYNQ](../PYNQ/notebooks/README.md)

Depois que o notebook programar o overlay, compare o FCLK0 efetivo com o
clock do build. Leia o valor em uma célula Python da placa.

```python
from pynq import Clocks

print(Clocks.fclk0_mhz)
```

Compare as previsões e a acurácia por lote com os resultados da simulação.
Se houver diferença, compare os scores de algumas imagens antes de repetir
as 10.000 inferências. A latência impressa no notebook inclui a ida e volta
via DMA e o custo do software, além da execução da MLP. Use os relatórios
roteados e os resultados da placa como evidências distintas da comparação.

Para versionar apenas os artefatos escolhidos, copie o par do overlay para
`PYNQ/overlays/` e os relatórios selecionados para `results/`.
