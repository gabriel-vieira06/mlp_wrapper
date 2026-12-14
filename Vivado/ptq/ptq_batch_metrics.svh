// Simulation-only reporting for the shared MNIST batch driver.
logic [31:0] pixel_codes [0:255];
logic signed [31:0] logits [0:9];
int confusion [0:9][0:9];
integer predictions_file, summary_file;
string topology, configuration, report_prefix;
longint frame_start, batch_start, batch_end, latency_sum = 0;

task automatic open_ptq_reports;
    integer lut_file, status;
    string header;
    foreach (confusion[i,j]) confusion[i][j] = 0;
    lut_file = $fopen("ptq_pixel_codes.mem", "r");
    if (!lut_file) $fatal(1, "Missing ptq_pixel_codes.mem");
    status = $fgets(header, lut_file);
    if (!status || $sscanf(header, "// %s %s", topology, configuration) != 2)
        $fatal(1, "Invalid PTQ pixel LUT header");
    $fclose(lut_file);
    $readmemh("ptq_pixel_codes.mem", pixel_codes);
    for (int i=0; i<256; i++)
        if ($isunknown(pixel_codes[i])) $fatal(1, "Missing PTQ code for byte %0d", i);
    report_prefix = $sformatf("ptq_%s_%s_batch_%02d", topology, configuration, BATCH_ID);
    predictions_file = $fopen({report_prefix, "_predictions.csv"}, "w");
    if (!predictions_file) $fatal(1, "Cannot create predictions CSV");
    $fwrite(predictions_file, "image_index,batch,label,prediction,latency_cycles");
    for (int k=0; k<10; k++) $fwrite(predictions_file, ",logit_%0d", k);
    $fdisplay(predictions_file, "");
endtask

task automatic record_ptq_prediction;
    longint latency;
    latency = cycles - frame_start + 1;
    latency_sum += latency;
    batch_end = cycles;
    confusion[current_label][prediction]++;
    $fwrite(predictions_file, "%0d,%0d,%0d,%0d,%0d",
            BATCH_ID*1000 + frames_done, BATCH_ID, current_label, prediction, latency);
    for (int k=0; k<10; k++) $fwrite(predictions_file, ",%0d", logits[k]);
    $fdisplay(predictions_file, "");
endtask

task automatic report_ptq_metrics;
    int support_count, predicted_count, tp;
    longint elapsed_cycles;
    real precision_digit, recall_digit, f1, macro_f1, weighted_f1;
    real mean_cycles, images_per_s;
    string row;
    elapsed_cycles = batch_end - batch_start + 1;
    mean_cycles = real'(latency_sum) / frames_done;
    images_per_s = 50000000.0 * frames_done / elapsed_cycles;
    macro_f1 = 0;
    weighted_f1 = 0;
    summary_file = $fopen({report_prefix, "_metrics.json"}, "w");
    if (!summary_file) $fatal(1, "Cannot create metrics JSON");
    $fdisplay(summary_file, "{");
    $fdisplay(summary_file, "  \"topology_id\": \"%s\", \"configuration_id\": \"%s\",", topology, configuration);
    $fdisplay(summary_file, "  \"batch\": %0d, \"images\": %0d, \"correct\": %0d,", BATCH_ID, frames_done, correct);
    $fdisplay(summary_file, "  \"accuracy\": %.10f, \"clock_hz\": 50000000,", real'(correct)/frames_done);
    $fdisplay(summary_file, "  \"elapsed_cycles\": %0d, \"mean_latency_cycles\": %.6f,", elapsed_cycles, mean_cycles);
    $fdisplay(summary_file, "  \"mean_latency_us\": %.6f, \"images_per_s\": %.6f,", mean_cycles/50.0, images_per_s);
    $fdisplay(summary_file, "  \"confusion_matrix\": [");
    $display("Confusion matrix (rows=true, columns=predicted)");
    for (int d=0; d<10; d++) begin
        row = "";
        for (int k=0; k<10; k++) begin
            if (k > 0) row = {row, ", "};
            row = {row, $sformatf("%0d", confusion[d][k])};
        end
        $display("  %0d: [%s]", d, row);
        $fwrite(summary_file, "    [%s]", row);
        if (d < 9) $fwrite(summary_file, ",");
        $fdisplay(summary_file, "");
    end
    $fdisplay(summary_file, "  ], \"per_class\": [");
    for (int d=0; d<10; d++) begin
        support_count = 0;
        predicted_count = 0;
        for (int k=0; k<10; k++) begin
            support_count += confusion[d][k];
            predicted_count += confusion[k][d];
        end
        tp = confusion[d][d];
        precision_digit = predicted_count ? real'(tp)/predicted_count : 0.0;
        recall_digit = support_count ? real'(tp)/support_count : 0.0;
        f1 = support_count + predicted_count ? 2.0*tp/(support_count + predicted_count) : 0.0;
        macro_f1 += f1/10.0;
        weighted_f1 += f1*support_count/frames_done;
        $display("Digit %0d: precision %.6f recall %.6f F1 %.6f support %0d",
                 d, precision_digit, recall_digit, f1, support_count);
        $fwrite(summary_file, "    {\"digit\":%0d,\"support\":%0d,\"precision\":%.10f,\"recall\":%.10f,\"f1\":%.10f}",
                d, support_count, precision_digit, recall_digit, f1);
        if (d < 9) $fwrite(summary_file, ",");
        $fdisplay(summary_file, "");
    end
    $fdisplay(summary_file, "  ], \"macro_f1\": %.10f, \"weighted_f1\": %.10f", macro_f1, weighted_f1);
    $fdisplay(summary_file, "}");
    $display("Macro F1 %.6f, weighted F1 %.6f. RTL at 50 MHz: %.2f cycles/image latency (%.3f us), %.3f images/s",
             macro_f1, weighted_f1, mean_cycles, mean_cycles/50.0, images_per_s);
    $display("Reports: %s_predictions.csv and %s_metrics.json", report_prefix, report_prefix);
    $fclose(summary_file);
    $fclose(predictions_file);
endtask
