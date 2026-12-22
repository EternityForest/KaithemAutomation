/**
 * Perspective Transform - Computes perspective transformation matrix for 4-point mapping
 *
 * Self-contained: the small matrix operations this needs (transpose,
 * matrix multiply, inverse) are implemented below instead of using
 * numeric.js. numeric.js generates functions (including `clone`, which
 * `inv` relies on) via `new Function(...)` whose bodies reference a bare
 * global `numeric`; that global only exists under Node, so in the
 * browser bundle every such call throws "numeric is not defined".
 */

function transpose(matA) {
  return matA[0].map((_, col) => matA.map((row) => row[col]));
}

function multiplyMatrices(matA, matB) {
  return matA.map((row) =>
    matB[0].map((_, col) =>
      row.reduce((sum, value, k) => sum + value * matB[k][col], 0)
    )
  );
}

// Gauss-Jordan inverse with partial pivoting. Throws on singular input.
function invertMatrix(matrix) {
  const n = matrix.length;
  const aug = matrix.map((row, i) => [
    ...row,
    ...Array.from({ length: n }, (_, j) => (i === j ? 1 : 0)),
  ]);

  for (let col = 0; col < n; col++) {
    let pivotRow = col;
    let pivotAbs = Math.abs(aug[col][col]);
    for (let row = col + 1; row < n; row++) {
      const value = Math.abs(aug[row][col]);
      if (value > pivotAbs) {
        pivotAbs = value;
        pivotRow = row;
      }
    }
    if (pivotAbs < 1e-12) {
      throw new Error('Singular matrix');
    }
    if (pivotRow !== col) {
      [aug[col], aug[pivotRow]] = [aug[pivotRow], aug[col]];
    }

    const pivot = aug[col][col];
    for (let j = 0; j < 2 * n; j++) {
      aug[col][j] /= pivot;
    }
    for (let row = 0; row < n; row++) {
      if (row === col) continue;
      const factor = aug[row][col];
      if (factor === 0) continue;
      for (let j = 0; j < 2 * n; j++) {
        aug[row][j] -= factor * aug[col][j];
      }
    }
  }

  return aug.map((row) => row.slice(n));
}

function multiplyMatrixVector(matrix, vector) {
  return matrix.map((row) =>
    row.reduce((sum, value, k) => sum + value * vector[k], 0)
  );
}

/**
 * Calculate perspective transformation coefficients
 */
function getNormalizationCoefficients(sourcePoints, destinationPoints, isInverse) {
  if (isInverse) {
    const temporary = destinationPoints;
    destinationPoints = sourcePoints;
    sourcePoints = temporary;
  }

  // Build system matrix
  const matA = [
    [sourcePoints[0], sourcePoints[1], 1, 0, 0, 0, -1*destinationPoints[0]*sourcePoints[0], -1*destinationPoints[0]*sourcePoints[1]],
    [0, 0, 0, sourcePoints[0], sourcePoints[1], 1, -1*destinationPoints[1]*sourcePoints[0], -1*destinationPoints[1]*sourcePoints[1]],
    [sourcePoints[2], sourcePoints[3], 1, 0, 0, 0, -1*destinationPoints[2]*sourcePoints[2], -1*destinationPoints[2]*sourcePoints[3]],
    [0, 0, 0, sourcePoints[2], sourcePoints[3], 1, -1*destinationPoints[3]*sourcePoints[2], -1*destinationPoints[3]*sourcePoints[3]],
    [sourcePoints[4], sourcePoints[5], 1, 0, 0, 0, -1*destinationPoints[4]*sourcePoints[4], -1*destinationPoints[4]*sourcePoints[5]],
    [0, 0, 0, sourcePoints[4], sourcePoints[5], 1, -1*destinationPoints[5]*sourcePoints[4], -1*destinationPoints[5]*sourcePoints[5]],
    [sourcePoints[6], sourcePoints[7], 1, 0, 0, 0, -1*destinationPoints[6]*sourcePoints[6], -1*destinationPoints[6]*sourcePoints[7]],
    [0, 0, 0, sourcePoints[6], sourcePoints[7], 1, -1*destinationPoints[7]*sourcePoints[6], -1*destinationPoints[7]*sourcePoints[7]],
  ];

  const matB = destinationPoints;

  try {
    const matAT = transpose(matA);
    const matATA = multiplyMatrices(matAT, matA);
    const matC = invertMatrix(matATA);
    const matD = multiplyMatrices(matC, matAT);
    const matX = multiplyMatrixVector(matD, matB);

    for (let i = 0; i < matX.length; i++) {
      matX[i] = Math.round(matX[i] * 10_000_000_000) / 10_000_000_000;
    }
    matX[8] = 1;

    return matX;
  } catch (error) {
    console.error("Perspective transform error:", error);
    return [1, 0, 0, 0, 1, 0, 0, 0, 1];
  }
}

/**
 * Perspective Transform Class
 */
export class PerspT {
  constructor(sourcePoints, destinationPoints) {
    this.srcPts = sourcePoints;
    this.dstPts = destinationPoints;
    this.coeffs = getNormalizationCoefficients(this.srcPts, this.dstPts, false);
    this.coeffsInv = getNormalizationCoefficients(this.srcPts, this.dstPts, true);
  }

  transform(x, y) {
    const divisor = this.coeffs[6] * x + this.coeffs[7] * y + 1;
    return [
      (this.coeffs[0] * x + this.coeffs[1] * y + this.coeffs[2]) / divisor,
      (this.coeffs[3] * x + this.coeffs[4] * y + this.coeffs[5]) / divisor,
    ];
  }

  transformInverse(x, y) {
    const divisor = this.coeffsInv[6] * x + this.coeffsInv[7] * y + 1;
    return [
      (this.coeffsInv[0] * x + this.coeffsInv[1] * y + this.coeffsInv[2]) / divisor,
      (this.coeffsInv[3] * x + this.coeffsInv[4] * y + this.coeffsInv[5]) / divisor,
    ];
  }
}

export default PerspT;
