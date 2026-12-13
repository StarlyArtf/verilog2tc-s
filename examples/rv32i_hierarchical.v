// Single-cycle, little-endian RV32I core. Memory reads are combinational.
// A data store commits on posedge clk using the four byte write strobes.
// A trap freezes the faulting PC and reports a cause until synchronous reset.
module rv32i_hierarchical #(
    parameter [31:0] RESET_PC = 32'h00000000
) (
    input  wire        clk,
    input  wire        rst,
    output wire [31:0] imem_addr,
    input  wire [31:0] imem_rdata,
    output wire [31:0] dmem_addr,
    input  wire [31:0] dmem_rdata,
    output wire [31:0] dmem_wdata,
    output wire [3:0]  dmem_wstrb,
    output wire        dmem_read,
    output reg         trap,
    output reg  [3:0]  trap_cause
);
    localparam [6:0] OP_LUI    = 7'h37,
                     OP_AUIPC  = 7'h17,
                     OP_JAL    = 7'h6f,
                     OP_JALR   = 7'h67,
                     OP_BRANCH = 7'h63,
                     OP_LOAD   = 7'h03,
                     OP_STORE  = 7'h23,
                     OP_IMM    = 7'h13,
                     OP_REG    = 7'h33,
                     OP_FENCE  = 7'h0f,
                     OP_SYSTEM = 7'h73;

    reg [31:0] pc, next_pc, result;
    reg        write_rd, load, fault;
    reg [3:0]  store_mask, cause;
    wire [31:0] instr = imem_rdata;
    wire [31:0] fields, imm_i, imm_u, memory_offset, pc_offset;
    wire [6:0] opcode, funct7;
    wire [2:0] funct3;
    wire [4:0] rd, rs1, rs2;
    assign {opcode, funct3, funct7, rd, rs1, rs2} = fields;

    rv32i_decoder decoder (
        .instr(instr), .fields(fields), .imm_i(imm_i), .imm_u(imm_u),
        .memory_offset(memory_offset), .pc_offset(pc_offset)
    );

    wire [31:0] a, b;
    wire retire = !rst && !trap && !fault;
    rv32i_regfile register_file (
        .clk(clk), .rst(rst), .we(retire && write_rd),
        .rs1(rs1), .rs2(rs2), .rd(rd), .result(result), .a(a), .b(b)
    );

    wire [31:0] pc_plus_4 = pc + 32'd4;
    wire [31:0] pc_relative = pc + pc_offset;
    wire [31:0] addr = a + memory_offset;
    wire [1:0] byte_index = addr[1:0];
    wire [4:0] byte_shift = {byte_index, 3'b000};
    wire [31:0] load_data = dmem_rdata >> byte_shift;

    assign imem_addr = pc;
    assign dmem_addr = {addr[31:2], 2'b00};
    assign dmem_wdata = b << byte_shift;
    assign dmem_wstrb = retire ? (store_mask << byte_index) : 4'b0;
    assign dmem_read = retire && load;

    wire [31:0] rhs = opcode == OP_IMM ? imm_i : b;
    wire [31:0] alu_result;
    wire [2:0] compare;
    wire equal, less_signed, less_unsigned;
    assign {equal, less_signed, less_unsigned} = compare;

    rv32i_alu alu (
        .a(a), .b(b), .rhs(rhs), .funct3(funct3), .alternate(instr[30]),
        .is_reg(opcode == OP_REG), .result(alu_result), .compare(compare)
    );
    reg branch_taken, branch_valid;

    always @* begin
        branch_valid = 1'b1;
        branch_taken = 1'b0;
        case (funct3)
            3'b000: branch_taken = equal;
            3'b001: branch_taken = !equal;
            3'b100: branch_taken = less_signed;
            3'b101: branch_taken = !less_signed;
            3'b110: branch_taken = less_unsigned;
            3'b111: branch_taken = !less_unsigned;
            default: branch_valid = 1'b0;
        endcase
    end

    always @* begin
        next_pc = pc_plus_4;
        result = 32'b0;
        write_rd = 1'b0;
        load = 1'b0;
        store_mask = 4'b0;
        fault = 1'b0;
        cause = 4'd2; // Illegal instruction, unless overridden below.

        case (opcode)
            OP_LUI, OP_AUIPC: begin
                result = opcode == OP_LUI ? imm_u : pc_relative;
                write_rd = 1'b1;
            end
            OP_JAL: begin
                next_pc = pc_relative;
                result = pc_plus_4;
                write_rd = 1'b1;
            end
            OP_JALR: begin
                next_pc = {addr[31:1], 1'b0};
                result = pc_plus_4;
                write_rd = 1'b1;
                fault = funct3 != 3'b000;
            end
            OP_BRANCH: begin
                if (branch_taken)
                    next_pc = pc_relative;
                fault = !branch_valid;
            end
            OP_LOAD: begin
                load = 1'b1;
                write_rd = 1'b1;
                case (funct3)
                    3'b000: result = {{24{load_data[7]}}, load_data[7:0]};   // LB
                    3'b100: result = {24'b0, load_data[7:0]};               // LBU
                    3'b001, 3'b101: begin                                // LH, LHU
                        result = {{16{!funct3[2] && load_data[15]}}, load_data[15:0]};
                        fault = byte_index[0];
                        cause = 4'd4;
                    end
                    3'b010: begin                                         // LW
                        result = load_data;
                        fault = byte_index != 2'b00;
                        cause = 4'd4;
                    end
                    default: fault = 1'b1;
                endcase
            end
            OP_STORE: begin
                case (funct3)
                    3'b000: store_mask = 4'b0001;                          // SB
                    3'b001: begin                                         // SH
                        store_mask = 4'b0011;
                        fault = byte_index[0];
                        cause = 4'd6;
                    end
                    3'b010: begin                                         // SW
                        store_mask = 4'b1111;
                        fault = byte_index != 2'b00;
                        cause = 4'd6;
                    end
                    default: fault = 1'b1;
                endcase
            end
            OP_IMM, OP_REG: begin
                write_rd = 1'b1;
                result = alu_result;

                if (opcode == OP_REG)
                    fault = funct7 != 7'h00 &&
                            !(funct7 == 7'h20 && (funct3 == 3'b000 || funct3 == 3'b101));
                else if (funct3 == 3'b001 || funct3 == 3'b101)
                    fault = funct7 != 7'h00 && !(funct7 == 7'h20 && funct3 == 3'b101);
            end
            OP_FENCE: begin
                // The memory interface completes accesses in program order.
                fault = funct3 != 3'b000;
            end
            OP_SYSTEM: begin
                fault = 1'b1;
                case (instr)
                    32'h00000073: cause = 4'd8; // ECALL
                    32'h00100073: cause = 4'd3; // EBREAK
                    default: cause = 4'd2;
                endcase
            end
            default: fault = 1'b1;
        endcase

        if (pc[1:0] != 2'b00 || (!fault && next_pc[1:0] != 2'b00)) begin
            fault = 1'b1;
            cause = 4'd0;
        end
    end

    always @(posedge clk) begin
        if (rst) begin
            pc <= RESET_PC;
            trap <= 1'b0;
            trap_cause <= 4'b0;
        end else if (!trap) begin
            if (fault) begin
                trap <= 1'b1;
                trap_cause <= cause;
            end else begin
                pc <= next_pc;
            end
        end
    end
endmodule

// Instruction fields and immediate selection. Field order matches the top-level assignment.
module rv32i_decoder (
    input  wire [31:0] instr,
    output wire [31:0] fields, imm_i, imm_u, memory_offset, pc_offset
);
    wire [6:0] opcode = instr[6:0];
    assign fields = {opcode, instr[14:12], instr[31:25], instr[11:7], instr[19:15], instr[24:20]};
    assign imm_i = {{20{instr[31]}}, instr[31:20]};
    assign imm_u = {instr[31:12], 12'b0};
    wire [31:0] imm_s = {{20{instr[31]}}, instr[31:25], instr[11:7]};
    wire [31:0] imm_b = {{19{instr[31]}}, instr[31], instr[7],
                         instr[30:25], instr[11:8], 1'b0};
    wire [31:0] imm_j = {{11{instr[31]}}, instr[31], instr[19:12],
                         instr[20], instr[30:21], 1'b0};

    assign memory_offset = opcode == 7'h23 ? imm_s : imm_i;
    assign pc_offset = opcode == 7'h6f ? imm_j : opcode == 7'h63 ? imm_b : imm_u;
endmodule

// Shared integer ALU and the three comparisons used by conditional branches.
module rv32i_alu (
    input  wire [31:0] a, b, rhs,
    input  wire [2:0]  funct3,
    input  wire        alternate, is_reg,
    output reg  [31:0] result,
    output wire [2:0]  compare
);
    wire [4:0] shamt = rhs[4:0];
    wire signed [31:0] signed_a = a;
    wire [31:0] arithmetic_right = signed_a >>> shamt;
    assign compare = {(a == b), (signed_a < $signed(b)), (a < b)};

    always @* begin
        case (funct3)
            3'b000: result = is_reg && alternate ? a - b : a + rhs;
            3'b001: result = a << shamt;
            3'b010: result = {31'b0, signed_a < $signed(rhs)};
            3'b011: result = {31'b0, a < rhs};
            3'b100: result = a ^ rhs;
            3'b101: result = alternate ? arithmetic_right : a >> shamt;
            3'b110: result = a | rhs;
            3'b111: result = a & rhs;
        endcase
    end
endmodule

// Two asynchronous reads, one synchronous write and a hardwired-zero x0.
module rv32i_regfile (
    input wire clk, rst, we,
    input wire [4:0] rs1, rs2, rd,
    input wire [31:0] result,
    output wire [31:0] a, b
);
    // Static indices turn these into word registers and two trees of word muxes.
    wire [31:0] read_a [1:63];
    wire [31:0] read_b [1:63];
    assign a = read_a[1];
    assign b = read_b[1];

    assign read_a[32] = 32'b0;
    assign read_b[32] = 32'b0;
    genvar index, level, slot;
    generate
        for (index = 1; index < 32; index = index + 1) begin : g_register
            localparam [4:0] NUMBER = index;
            reg [31:0] value;
            always @(posedge clk) begin
                if (rst)
                    value <= 32'b0;
                else if (we && rd == NUMBER)
                    value <= result;
            end
            assign read_a[32 + index] = value;
            assign read_b[32 + index] = value;
        end

        for (level = 0; level < 5; level = level + 1) begin : g_read_level
            for (slot = 0; slot < (1 << level); slot = slot + 1) begin : g_read_mux
                localparam NODE = (1 << level) + slot;
                assign read_a[NODE] = rs1[4 - level] ? read_a[2*NODE + 1] : read_a[2*NODE];
                assign read_b[NODE] = rs2[4 - level] ? read_b[2*NODE + 1] : read_b[2*NODE];
            end
        end
    endgenerate

endmodule
