// The three registered reads map to the native DRAM pipeline.
module native_dram (
    input wire clk, we,
    input wire [4:0] ra, wa,
    input wire [63:0] data,
    output reg [63:0] q = 0
);
    (* tc_ram_type = "DRAM", tc_pipeline_depth = 3, tc_little_endian = 0 *)
    reg [63:0] mem [0:31];
    reg [63:0] first = 0, second = 0;
    integer i;
    initial for (i = 0; i < 32; i = i + 1) mem[i] = 0;
    always @(posedge clk) begin
        if (we) mem[wa] <= data;
        first <= mem[ra];
        second <= first;
        q <= second;
    end
endmodule
