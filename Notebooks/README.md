# Treinamento, exportação e avaliação MNIST

Os [notebooks do estudo de PTQ](README_PTQ.md) usam partições próprias de
calibração e validação para comparar formatos de largura reduzida por camada.

O fluxo de treinamento e exportação de 32 bits está documentado abaixo.
Seus notebooks estão disponíveis no histórico do Git. Cada um treina uma
topologia em CPU, exporta os pesos e vieses para o Vivado e avalia as
10.000 imagens dos dez lotes usados na validação PYNQ-Z1.

| Topologia | Camadas | Notebook no histórico | Google Colab |
| --- | --- | --- | --- |
| `64_32` | 784 → 64 → 32 → 10 | [Treinar 64_32](https://github.com/gabriel-vieira06/mlp_wrapper/blob/ea41f5b4b75b13a87dcd95a027b4bb526bb41021/Notebooks/backup_mlp_train_and_export.ipynb) | [Abrir 64_32 no Colab](https://colab.research.google.com/github/gabriel-vieira06/mlp_wrapper/blob/ea41f5b4b75b13a87dcd95a027b4bb526bb41021/Notebooks/backup_mlp_train_and_export.ipynb) |
| `256` | 784 → 256 → 10 | [Treinar 256](https://github.com/gabriel-vieira06/mlp_wrapper/blob/ea41f5b4b75b13a87dcd95a027b4bb526bb41021/Notebooks/mlp_256_train_and_export.ipynb) | [Abrir 256 no Colab](https://colab.research.google.com/github/gabriel-vieira06/mlp_wrapper/blob/ea41f5b4b75b13a87dcd95a027b4bb526bb41021/Notebooks/mlp_256_train_and_export.ipynb) |
| `256_128` | 784 → 256 → 128 → 10 | [Treinar 256_128](https://github.com/gabriel-vieira06/mlp_wrapper/blob/ea41f5b4b75b13a87dcd95a027b4bb526bb41021/Notebooks/mlp_256_128_train_and_export.ipynb) | [Abrir 256_128 no Colab](https://colab.research.google.com/github/gabriel-vieira06/mlp_wrapper/blob/ea41f5b4b75b13a87dcd95a027b4bb526bb41021/Notebooks/mlp_256_128_train_and_export.ipynb) |
| `500_500` | 784 → 500 → 500 → 10 | [Treinar 500_500](https://github.com/gabriel-vieira06/mlp_wrapper/blob/ea41f5b4b75b13a87dcd95a027b4bb526bb41021/Notebooks/mlp_500_500_train_and_export.ipynb) | [Abrir 500_500 no Colab](https://colab.research.google.com/github/gabriel-vieira06/mlp_wrapper/blob/ea41f5b4b75b13a87dcd95a027b4bb526bb41021/Notebooks/mlp_500_500_train_and_export.ipynb) |
| `512_256_128` | 784 → 512 → 256 → 128 → 10 | [Treinar 512_256_128](https://github.com/gabriel-vieira06/mlp_wrapper/blob/ea41f5b4b75b13a87dcd95a027b4bb526bb41021/Notebooks/mlp_512_256_128_train_and_export.ipynb) | [Abrir 512_256_128 no Colab](https://colab.research.google.com/github/gabriel-vieira06/mlp_wrapper/blob/ea41f5b4b75b13a87dcd95a027b4bb526bb41021/Notebooks/mlp_512_256_128_train_and_export.ipynb) |

## Executar no Google Colab

1. Abra o link do Colab na tabela, revise os parâmetros da topologia e
   execute todas as células.
2. A primeira célula de código usa os pacotes do ambiente padrão do Colab
   e procura um checkout com os módulos e lotes do projeto. Em um ambiente
   novo ela clona a branch pública `topologies` com histórico raso em
   `/content/mlp_wrapper`.
3. Os resultados ficam em `Notebooks/.local/runs/` dentro do checkout por
   padrão. Para baixar `mem/`, `metrics.json` e `predictions.csv` em um ZIP,
   defina `DOWNLOAD_RESULTS = True` nos parâmetros antes de executar tudo.
   Se a execução já terminou, defina o valor na célula final e execute-a
   para baixar os arquivos existentes.

Os arquivos do ambiente Colab são temporários. Para salvar diretamente no
Google Drive, monte-o pela aba **Arquivos** do Colab e escolha em `OUTPUT_DIR`
um caminho novo sob `/content/drive/MyDrive/`.

Se a sessão do Colab já tiver um checkout anterior ao Q4.28, salve os
resultados da sessão e use um ambiente novo para baixar a branch atual.

## Executar no Jupyter local

Abra o notebook da topologia no Jupyter com o ambiente Python do repositório.
Use a pasta `Notebooks/` do checkout para localizar `mlp_training.py`, revise
os parâmetros e execute todas as células.
[Configuração do ambiente](../README.md#python-environment)

## Parâmetros

O treino usa as imagens de treinamento do MNIST, com 15 épocas, lote de 64
imagens, taxa de aprendizado de `0.001` e semente `42`. `DATA_DIR` pode apontar
para um cache MNIST existente. Cada execução usa um novo diretório em
`Notebooks/.local/runs/` por padrão. Se escolher outro `OUTPUT_DIR`, use um
caminho que ainda não exista. Execute novamente a célula de parâmetros para
gerar outro nome de execução.

Para avaliar pesos já treinados, defina `EXISTING_MEMORIES` com o caminho dos
arquivos `mlp_<topologia>_H*.mem`. Esse modo copia os arquivos fornecidos
byte a byte e avalia o modelo inteiro com as palavras originais. O arquivo
`weight_format.txt` identifica o formato dos pesos e vieses. Diretórios sem
esse arquivo são lidos no formato legado Q10.22. Para comparar com uma medição
na placa, use o diretório de memória da síntese do bitstream implantado.

## Métricas e arquivos

O relatório mostra acurácia global e por lote, precisão, recall, F1 por
dígito, F1 macro e ponderado, e matrizes de confusão com os rótulos
verdadeiros nas linhas e as previsões nas colunas. Uma execução com treinamento
também mostra a concordância entre o modelo PyTorch em ponto flutuante e a
referência em ponto fixo. Ambos recebem os mesmos pixels dos lotes versionados.
Pixels, ativações e escores do RTL usam Q10.22. Para pesos e vieses em Q4.28,
a referência inteira alinha os vieses com sinal à escala dos produtos.
Para comparar com a placa, use as métricas do modo `rtl` para o mesmo ID de
lote. A latência e a vazão do FPGA são medidas pelo notebook executado na placa.
[Validação PYNQ-Z1](../PYNQ/notebooks/README.md)

- **`mem/`** reúne os pesos e vieses com os nomes esperados pelo Vivado. As
  novas exportações usam Q4.28, com quatro bits inteiros incluindo o sinal e
  28 bits fracionários, e saturam no intervalo `[-8, 8 - 2^-28]`. Cada palavra
  de 32 bits usa oito dígitos hexadecimais. Mantenha `weight_format.txt`, com
  o conteúdo `Q4.28`, junto aos arquivos `.mem` para o script de geração do
  projeto selecionar o formato. Passe o diretório `mem/` após o diretório de
  saída no comando de criação.
  [Geração do projeto](../scripts/README.md#create-a-topology-project)
- **`metrics.json`** registra métricas e hashes para identificar os arquivos
  usados na execução.
- **`predictions.csv`** registra rótulo, previsões e os dez escores inteiros
  do RTL por imagem.

As estimativas de armazenamento usam palavras de 32 bits. A utilização de
BRAM e DSP depende da síntese da topologia.

Por exemplo, gere um projeto `256_128` com as memórias de uma execução
usando um diretório de projeto novo e substituindo o caminho de `mem/`.

```sh
vivado -mode batch -source Vivado/topologies/256_128/create_project.tcl \
  -tclargs ../mlp_256_128_treinado /caminho/da/execucao/mem
```
