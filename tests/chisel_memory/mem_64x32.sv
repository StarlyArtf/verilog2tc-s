module mem_64x32(
    input wire clock,
    input wire [5:0] addr,
    input wire [31:0] write_data,
    input wire [3:0] byte_mask,
    output wire [31:0] read_data
);
    reg [31:0] Memory [0:63];
    integer i;

    initial begin
        for (i = 0; i < 64; i = i + 1)
            Memory[i] = 0;
    end

    assign read_data = Memory[addr];

    always @(posedge clock) begin
        if (byte_mask[0]) Memory[addr][7:0] <= write_data[7:0];
        if (byte_mask[1]) Memory[addr][15:8] <= write_data[15:8];
        if (byte_mask[2]) Memory[addr][23:16] <= write_data[23:16];
        if (byte_mask[3]) Memory[addr][31:24] <= write_data[31:24];
    end
endmodule
